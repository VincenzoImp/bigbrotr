"""One supervisor for both runners. The wave owns scheduling and the train owns merges."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent


def output(*argv, cwd=ROOT, body=None):
    return subprocess.check_output(argv, cwd=cwd, input=body, text=True, timeout=300).strip()


def repository():
    target = output("gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner")
    for args in ([], ["--push"]):
        url = output("git", "remote", "get-url", *args, "origin")
        if not re.fullmatch(r"(?:https://github.com/|git@github.com:|ssh://git@github.com/)" + re.escape(target) + r"(?:\.git)?", url, re.I):
            raise RuntimeError("origin and gh must target the same GitHub repository")
    return target


def review(report, job):
    lines = [line.rstrip() for line in report.strip().splitlines()]
    if not lines or not lines[0].startswith(job["report"]):
        return False
    if job["report"] == "Dogfood:":
        return bool(re.fullmatch(r"Dogfood: \d+ findings?", lines[0]))
    if job["report"] != "Review:":
        return (lines[0][len(job["report"]):].strip() in ("must-fix", "no must-fix") and len(lines) >= 3
                and re.fullmatch(r"Head: [a-f0-9]{7,40}", lines[1]) and lines[2].startswith("Paths: "))
    if lines[0] not in ("Review: must-fix", "Review: no must-fix") or len(lines) < 2:
        return False
    head = re.fullmatch(r"Head: ([a-f0-9]{7,40})", lines[1])
    plan = len(lines) > 2 and lines[2] == "Mode: plan"
    if not head or not job["head"].startswith(head[1]) or job["plan"] != plan:
        return False
    body = "\n".join(lines[3 if plan else 2:])
    sections = re.split(r"(?im)^(?:#{1,6}[ \t]+|\*\*)?(Acceptance|Not checked)(?::(?:\*\*)?|\*\*:?|[ \t]*$)", body)
    if len(sections) != 5 or sections[1].lower() != "acceptance" or sections[3].lower() != "not checked":
        return False
    items = [line.strip() for line in sections[2].splitlines() if line.strip()]
    return bool(items and sections[4].strip() and all(
        re.fullmatch(r"- (?:met|not met|cannot tell): \S.*", item, re.I) for item in items))


def current(job):
    return "head" not in job or output("gh", "pr", "view", str(job["number"]), "--json", "headRefOid,state",
                                      "--jq", 'select(.state == "OPEN") | .headRefOid') == job["head"]


def retry_role(models, role, choices):
    name = models[role].split("/")[0]
    return next((key for key in choices if models[key].split("/")[0] != name), None)


def guard_push(wt, head):
    # The PR checkout may predate the hook. Pin the supervisor's hook for this worker only.
    hooks = ROOT / "tools/hooks"
    if not os.access(hooks / "pre-push", os.X_OK):
        raise RuntimeError("missing pre-push hook")
    admin = Path(output("git", "rev-parse", "--absolute-git-dir", cwd=wt))
    (admin / "expected-head").write_text(head + "\n")
    env = os.environ.copy()
    index = int(env.get("GIT_CONFIG_COUNT", 0))
    env["GIT_CONFIG_COUNT"] = str(index + 1)
    env["GIT_CONFIG_KEY_%d" % index] = "core.hooksPath"
    env["GIT_CONFIG_VALUE_%d" % index] = str(hooks)
    return env


class QuotaLimit(Exception):
    """Wait for quota before restarting the wave."""


def invoke(wt, job, profile):
    env = None

    def call(agent, brief, role=None):
        cmd = [str(wt / "tools/agent"), "--runner", profile["runner"], "--task", str(job["number"])]
        if role:
            cmd.extend(["--model-role", role])
        # Stop the whole worker group if it hangs. Keep its checkout on a partial write.
        with subprocess.Popen(cmd + [agent, brief], cwd=wt, env=env, stdout=subprocess.PIPE, text=True, start_new_session=True) as proc:
            try:
                text, _ = proc.communicate(timeout=6 * 3600)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                raise RuntimeError("worker timed out")
            return subprocess.CompletedProcess(cmd, proc.returncode, text)

    brief = job["brief"]
    if job.get("fix"):
        for role in ("coordinator", "coordinator", "coordinator_fallback"):
            reply = call("coordinator", brief, role)
            if reply.returncode == 0:
                brief += "\n" + reply.stdout.strip()
                break
        else:
            if reply.returncode == 75:
                raise QuotaLimit("coordinator usage limit")
            raise RuntimeError("coordinator and fallback failed")
        if not current(job):
            return None
        env = guard_push(wt, job["head"])
        brief += ("\nScheduled head: " + job["head"] +
                  ". Check out this exact commit detached. If the PR head changed, stop without editing or pushing.")
    result = call(job["agent"], brief, job.get("role"))
    if result.returncode == 75:
        if not current(job):
            return None
        role = job.get("role") or profile["agents"][job["agent"]]["role"]
        retry = retry_role(profile["models"], role, profile.get("usage_retry", []))
        if retry:
            result = call(job["agent"], brief, retry)
    if result.returncode == 75:
        raise QuotaLimit("worker usage limit")
    if result.returncode:
        raise RuntimeError("agent failed")
    return result.stdout.strip()


def published(wt, base=None):
    if output("git", "status", "--porcelain", cwd=wt):
        return False
    head = output("git", "rev-parse", "HEAD", cwd=wt)
    if head == base:
        return True
    known = output("git", "for-each-ref", "--format=%(objectname)", "--contains", head, "refs/remotes/origin", cwd=wt)
    if not known:
        return False
    # A branch may have disappeared or been rewritten since the last fetch.
    live = output("git", "ls-remote", "--heads", "origin", cwd=wt)
    return not set(known.splitlines()).isdisjoint(line.split()[0] for line in live.splitlines())


def unfinished(repo):
    for wt in (repo / ".claude/worktrees").glob("*"):
        if (wt / ".git").exists() and not published(wt):
            return wt
    return None


def clean(wt, base, repo=ROOT):
    if not published(wt, base):
        return False
    output("git", "worktree", "remove", str(wt), cwd=repo)
    return True


class Retained(Exception):
    """The owner must check a worktree or claim before the next start."""


def worker(job, profile, state):
    number = str(job["number"])
    if job["agent"] == "publish":
        p = subprocess.run(["tools/publish-issues", "plan/wave"], cwd=ROOT, stderr=subprocess.PIPE, text=True)
        if p.returncode and "open_issues of tools/profile" not in p.stderr:
            raise RuntimeError("publication failed")
        return
    base = output("git", "rev-parse", "HEAD")
    directory = ROOT.parent / ("." + ROOT.name + "-workers")
    directory.mkdir(mode=0o700, exist_ok=True)
    wt = Path(tempfile.mkdtemp(prefix=job["agent"] + "-" + number + "-", dir=directory))
    marker = state / wt.name
    marker.write_text(json.dumps(dict(path=str(wt), task=number, base=base, runner=profile["runner"])))
    try:
        output("git", "worktree", "add", "--quiet", "--detach", str(wt), base)
    except Exception as error:
        raise Retained("worktree setup failed, inspect " + str(marker)) from error
    claimed = False
    try:
        if not current(job):
            return
        if job.get("claim"):
            # A timeout can follow a successful write. Compensate even on an ambiguous response.
            claimed = True
            output("gh", "issue", "edit", number, "--add-assignee", "@me")
        try:
            report = invoke(wt, job, profile)
        except Exception:
            if job.get("report") and not current(job):
                return
            raise
        if job.get("report"):
            if report is None or not current(job):
                return  # the next turn reviews the new head
            if not review(report, job):
                raise RuntimeError("invalid review or wrong head")
            kind = "pr" if "head" in job else "issue"
            output("gh", kind, "comment", number, "--body-file", "-", body=report)
    finally:
        try:
            if not clean(wt, base):
                raise Retained("local changes retained in " + str(wt))
            if claimed:
                output("gh", "issue", "edit", number, "--remove-assignee", "@me")
            marker.unlink()
        except (OSError, subprocess.SubprocessError) as error:
            raise Retained("inspect worktree and claim " + str(marker)) from error


def pending(jobs, active, slots):
    """Deduplicate per entity. A bounded review slot stays available beside long builds."""
    keys = set(active)
    for job in jobs:
        key = job["key"]
        limit = slots + int(slots > 1 and job["agent"] == "reviewer")
        if key not in keys and len(keys) < limit:
            keys.add(key)
            yield job


def snapshot():
    return json.loads(output("tools/status", "--json"))


def supervise(directory, runner, log, stop, poll=5, interval=120):
    os.environ["BIGBROTR_RUNNER"] = runner
    os.environ["GH_REPO"] = repository()
    if output("git", "branch", "--show-current") != "dev" or output("git", "status", "--porcelain"):
        raise RuntimeError("use a clean dev checkout")
    output("tools/agent", "--runner", runner, "--check")
    run = (directory / "loop.run").read_text().split()
    state = directory / "loop-jobs"
    state.mkdir(mode=0o700, exist_ok=True)
    if any(state.iterdir()):
        raise RuntimeError("inspect retained worktrees in " + str(state))
    previous = unfinished(ROOT)
    if previous:
        raise Retained("inspect the native Claude worktree before releasing claims: " + str(previous))
    active, failures = {}, {}
    train, first, due = None, True, 0
    start = time.monotonic()
    turns = 0
    policy = ["AGENTS.md", "docs/LOOP.md", ".claude", ".codex", "tools/roles", "tools/project.json",
              "tools/tick", "tools/dispatch.py", "tools/agent", "tools/profile"]
    original = output("git", "rev-parse", "HEAD")
    reload_policy = False
    with ThreadPoolExecutor(max_workers=1 + json.loads(output("tools/profile", "--json"))["C"]) as pool:
        while True:
            for key, future in list(active.items()):
                if future.done():
                    del active[key]
                    try:
                        future.result()
                        log("done " + key)
                        failures.pop(key, None)
                    except Exception as error:
                        log("failed %s: %s" % (key, error))
                        failures[key] = failures.get(key, 0) + 1
                        if failures[key] >= 3 or isinstance(error, (Retained, QuotaLimit)):
                            stop("worker " + key + " failed: " + str(error))
            if train and train.poll() is not None:
                if train.returncode in (3, 4):
                    stop("train exit %d" % train.returncode)
                failures["train"] = failures.get("train", 0) + 1 if train.returncode else 0
                if failures["train"] >= 3:
                    stop("train failed three times")
                train = None
                reload_policy = bool(output("git", "diff", "--name-only", original, "HEAD", "--", *policy))
            now = time.monotonic()
            stopped = (directory / "loop.stop").exists()
            if stopped or reload_policy or (directory / "loop.restart").exists() or turns >= 100 or now - start >= 6 * 3600:
                if not active and not train:
                    return not stopped
            elif now >= due:
                due = now + interval
                try:
                    wave = snapshot()
                    profile = json.loads(output("tools/profile", "--json"))
                    failures["status"] = 0
                except (subprocess.SubprocessError, ValueError) as error:
                    failures["status"] = failures.get("status", 0) + 1
                    log("status failed: %s" % error)
                    if failures["status"] >= 3:
                        stop("status failed three times")
                    continue
                if wave["current"].split()[0] not in run:
                    stop("run complete: current milestone " + wave["current"])
                    continue
                if (directory / "loop.stop").exists() or (directory / "loop.restart").exists():
                    continue
                if first:
                    for n in wave["assigned"]:
                        output("gh", "issue", "edit", str(n), "--remove-assignee", "@me")
                    first = False
                if not train:
                    train = subprocess.Popen(["tools/merge-train"], cwd=ROOT)
                jobs = list(pending(wave["jobs"], active, profile["C"]))
                turns += bool(jobs)
                for job in jobs:
                    key = job["key"]
                    log("start %s %s %s" % (runner, job["agent"], key))
                    active[key] = pool.submit(worker, job, profile, state)
            time.sleep(poll)


def self_test():
    models = dict(review="standard/high", workers="standard/medium", escalation="advanced/high")
    assert retry_role(models, "workers", ["review", "workers"]) is None
    assert retry_role(models, "workers", ["escalation"]) == "escalation"
    assert retry_role(models, "escalation", ["review"]) == "review"
    assert retry_role(models, "escalation", []) is None
    j = dict(report="Review:", head="a" * 40, plan=False)
    report = "Review: no must-fix\nHead: aaaaaaaa"
    body = "\nAcceptance:\n- met: covered by tests\nNot checked: staging"
    assert not review(report, j) and not review(report + "\nMode: plan", dict(j, plan=True))
    assert not review(report + "\nAcceptance:\nNot checked: nothing", j)
    assert not review(report + "\nAcceptance criteria pending\nNot checked staging", j)
    assert not review(report + "\nAcceptance: pending\nNot checked: staging", j)
    assert not review(report + "\nAcceptance: No requirements were marked met.\nNot checked: tests", j)
    assert not review(report + body.replace("covered by tests", "covered by tests\n- pending"), j)
    assert review(report + "\n### Acceptance\n- cannot tell: offline\n**Not checked:** staging", j)
    assert review(report + "\n**Acceptance**\n- not met: fails\n**Not checked**\nstaging", j)
    assert review(report + body, j) and not review(report.replace("aaaa", "bbbb") + body, j)
    assert not review(report + body, dict(j, plan=True))
    assert review(report + "\nMode: plan" + body, dict(j, plan=True))
    a = dict(key="issue-1", agent="implementer")
    b = dict(key="pr-3", agent="reviewer")
    assert not review("Record review: x: no must-fix", dict(report="Record review: x:"))
    assert review("Record review: x: no must-fix\nHead: aaaaaaaa\nPaths: x", dict(report="Record review: x:"))
    assert list(pending([], {}, 2)) == []
    assert list(pending([a, a, b], {}, 2)) == [a, b]
    assert list(pending([a, b], {"issue-1", "issue-2"}, 2)) == [b]
    assert list(pending([a, b], {"issue-1"}, 1)) == []
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / "repo"
        wt = repo / ".claude/worktrees/test"
        output("git", "init", "-q", str(repo))
        def commit():
            output("git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                   "-c", "commit.gpgsign=false", "commit", "-qm", "test", "--allow-empty", cwd=wt if wt.exists() else repo)
        commit()
        base = output("git", "rev-parse", "HEAD", cwd=repo)
        output("git", "worktree", "add", "-q", "--detach", str(wt), base, cwd=repo)
        (wt / "local").write_text("unfinished")
        assert unfinished(repo) == wt
        assert not clean(wt, base, repo) and (wt / "local").read_text() == "unfinished"
        (wt / "local").unlink()
        commit()
        assert unfinished(repo) == wt and not clean(wt, base, repo), "unpublished commit"
        output("git", "init", "--bare", "-q", str(Path(tmp) / "origin"))
        output("git", "remote", "add", "origin", str(Path(tmp) / "origin"), cwd=repo)
        output("git", "push", "-q", "origin", "HEAD:refs/heads/test", cwd=wt)
        assert unfinished(repo) is None
        tip = output("git", "rev-parse", "HEAD", cwd=wt)
        output("git", "update-ref", "-d", "refs/heads/test", cwd=Path(tmp) / "origin")
        assert unfinished(repo) == wt, "a stale tracking branch is not a published commit"
        output("git", "push", "-q", "origin", base + ":refs/heads/test", cwd=wt)
        output("git", "config", "core.hooksPath", "tools/hooks", cwd=repo)
        env = guard_push(wt, tip)
        assert not (wt / "tools/hooks").exists(), "old PR checkout without the new hook"
        push = subprocess.run(["git", "push", "origin", "HEAD:refs/heads/test"], cwd=wt, env=env, text=True, capture_output=True)
        assert push.returncode and "scheduled head changed" in push.stderr, push.stderr
        assert output("git", "rev-parse", "refs/heads/test", cwd=Path(tmp) / "origin") == base
        output("git", "update-ref", "refs/heads/test", tip, cwd=Path(tmp) / "origin")
        output("git", "fetch", "-q", "origin", cwd=repo)
        assert unfinished(repo) is None and clean(wt, base, repo) and not wt.exists()
    print("self-test ok")


if __name__ == "__main__":
    self_test()
