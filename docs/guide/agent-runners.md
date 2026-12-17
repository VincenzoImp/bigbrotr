# Run a wave with Claude Code or Codex

Choose a runner for the whole run. The two runners use the same
[role instructions](../../tools/roles/), [profile](../../tools/project.json),
issue queue, review rules and merge train. A handoff starts a fresh
conversation. Work is recovered from branches, issue numbers and PR heads.

## Inspect without starting work

From the checkout you intend to use, check both Git and GitHub. They must
point to the same repository. A fork has its own issues, PRs and rulesets.

```sh
git remote -v
gh repo view --json nameWithOwner
tools/profile --runner codex --json
tools/tick --dry-run --runner codex
tools/tick --dry-run --runner claude
```

The preview reads GitHub and prints the current jobs and their models. It
does not claim issues, start the train, write comments or call a model.

## Configure a development checkout

Use a dedicated development account and the host in [AGENTS.md](../../AGENTS.md).
The launchers give the agents full filesystem and network access without
approval prompts. Limit access to production data and credentials at the
operating system level. The project hooks catch mistakes. A shell command
can reach a protected file without naming it.

1. Complete the [handoff checks](../LOOP.md#handoff) on a clean `dev`.
   Confirm the worker environment, including `sccache` and its cache directory.
   Run one supervisor per repository across all hosts.
2. Sign in to the chosen CLI. For Claude Code, trust the development
   checkout. For Codex, trust the project and review the exact project
   hook in `/hooks`. Review again after a hook definition changes.
3. Run `tools/agent --check --runner claude` or
   `tools/agent --check --runner codex`. The latter asks the installed
   Codex app server for the effective hook and its trust status. It stops
   before inference if the required hook is missing or untrusted.
4. In a disposable checkout, verify that each runner can read a protected
   file and that the hook denies an attempted edit. Check the actual file
   and the CLI output.

## Start, stop and switch

```sh
tools/tick --start v0.2,v0.3 --runner claude
tools/status
tools/tick --stop "switch to Codex"
```

Wait for the supervisor to finish the current workers and train. Check
`tools/status` and the last `supervisor end` in the common Git directory's
`loop.log`. Then resume with the new runner.

```sh
tools/tick --resume --runner codex
tools/status
tools/signs --agents
```

Use `tools/tick --resume` to keep the saved runner and milestones.
Use `tools/tick --restart` to reload at a quiet point. A live supervisor
holds an exclusive lock in the shared Git directory. A second start or
resume fails before it can change the run. With tmux installed the
supervisor runs detached. Otherwise run the printed command in a persistent
terminal. The original `tools/tick --start v0.2` keeps the native Claude
loop with the default profile. Specify the runner for shared scheduling.

### Recovery

The supervisor creates one linked worktree per job beside the checkout.
It removes a clean worktree only when its head is the starting commit or
is reachable from a known branch tip still present on origin. If local
tracking branches are stale, fetch and verify the commits before cleanup.
A dirty checkout or unpublished
commit stops the run. Inspect `git worktree list` and the corresponding
record under `$(git rev-parse --git-common-dir)/loop-jobs/`. Each record
names the worktree, base, runner and task number.

A native Claude worktree under `.claude/worktrees` with local changes or
an unpublished head also blocks shared scheduling before claims are released.
After a crash, check that the old process has ended. Inspect the worktree,
preserve the changes on the issue branch and check the PR and assignee.
Remove only the resolved job record after recovery. Resume the run.
At the first turn it releases assignments for the current login with no
PR, as in the native loop. A pushed issue branch appears in the next brief.

## How a turn works

* Every two minutes the supervisor reads `tools/status --json`.
  `tools/next` selects work under the lane, dependency and capacity rules.
  The train still runs independently. An empty queue needs no inference.
* Each active job has a key. The supervisor skips duplicate jobs. Above
  one worker, a reviewer can run beside a full set of builds.
* A fresh reviewer returns a report. The supervisor checks its format
  and PR head and reads the head again before posting. The train decides
  whether a review counts. A changed head gets a fresh review.
* For a fix, a short coordinator call turns the status record into a brief.
  Two failures select the same runner's coordinator fallback once.
  The worktree records the scheduled PR head. The pre-push hook checks
  the remote tip against that commit before it runs the fast gate.
* On a worker usage limit, the supervisor tries the first role in
  `usage_retry` that uses a different model on the same runner, once.
  The default allows an advanced worker to retry on the standard model.
  With no eligible role or a second usage limit, the supervisor drains
  and stops. Resume when quota returns. Other stop conditions include
  three consecutive failed turns for a job or tool and train exit 3 or 4.
* A stop drains work. A restart reloads the code after the drain. A changed
  runner policy, six hours or 100 active turns also request a restart.

## Change models and effort

Edit [tools/project.json](../../tools/project.json) under the owner rules.

| Field | Effect |
|---|---|
| `default_runner` | Default for the launcher and profile |
| `runners.NAME.models` | Translate aliases such as `standard` into CLI model names |
| `roles` | Shared `alias/effort` for each scheduling decision |
| `runners.NAME.overrides` | Optional per-runner replacement for selected roles |
| `usage_retry` | Ordered worker fallback roles, or `[]` to disable retries |
| `agents` | Default role, delegation, Claude `max_turns` and Codex `max_items` per job |
| `worker_env` | Shared Cargo, Rust test and compiler cache settings |

For example, set `"overrides": {"deep": "advanced/high"}` beside
`models` in the Codex entry to change only its planner and deep reviews.
The profile checks names and aliases. The provider determines model access.
Commit the profile first. Run `tools/profile --runner claude --apply`
and commit any updated Claude defaults for native sessions. Check both
profiles with `tools/profile --runner NAME --check`.

Claude uses its native turn limit. One Codex execution is a single CLI
turn, so the launcher bounds the number of started items in its event
stream. This is a different unit. The supervisor also bounds a worker
call at six hours. Native nested agents are subject to each CLI's own
delegation rules. Adding another CLI needs an adapter for launch, trust,
limits and usage in addition to its model profile.

## Inspect one worker and its usage

Use a separate worktree for a direct, foreground call. The caller owns
the issue claim and worktree in this mode.

```sh
tools/agent --runner claude --task 42 implementer "Implement issue #42."
tools/agent --runner codex --task 73 --model-role escalation implementer "Fix PR #73 after review round 2."
tools/signs --agents --json
```

The launcher appends one record per invocation to `agent-usage.jsonl`
in the common Git directory. It records the selected profile, task number,
duration, exit code and reported usage. Fresh input includes Claude cache
writes. Cached input is counted separately. Missing usage is reported.
Prompts and answers are excluded from this file. Native CLI transcripts
have their own retention settings. `tools/signs --tokens` still reads
historical Claude transcripts.
