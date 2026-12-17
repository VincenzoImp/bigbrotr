# Agent runners

The worker role describes the job. The runner selects the CLI, model and
reasoning effort. `tools/project.json` holds the models by role. Its
`models` field is the Claude profile and `runner_models.codex` is the Codex
profile. The Codex worker reads the body of the same role definition used
by Claude Code. `tools/profile --runner codex` shows the selected models.

Start the next worker in its own worktree. Confirm that Git and GitHub
target the intended repository before launching it. Both runners use full
filesystem and network access without interactive approvals. The checkout
and credentials should be dedicated to the development run.

Give the next worker the same issue number,
or the PR number and the last review or gate failure. Push the current
branch and leave the reason for the handoff in the issue or PR before
switching. Both runners read the same Git and GitHub state. The new runner
starts a fresh conversation. The old runner must finish or stop first.

```sh
tools/agent --runner claude implementer "Implement issue #42."
tools/agent --runner codex --model-role escalation implementer "Fix PR #73 after review round 2."
```

For Codex, trust the project and review its `.codex/hooks.json` hook with
`/hooks` before starting a worker. Test a read of a protected file and the
denial of an edit in a disposable worktree. The hook applies the project
checks to shell and patch calls. The merge train still checks owner paths.

This command launches one foreground worker. `tools/tick` still supervises
the Claude Code coordinator. A coordinator can hand off a worker by
passing the issue or PR brief to the other runner.

## Coordinator portability

Keep the wave, review rules, and merge train shared. The next step is to
move the turn cadence into the supervisor and add one launch path per
runner. Save the selected runner alongside the milestones. A restart
must use that runner and its fallback model until the owner stops the run
and chooses a new runner. Keep empty polling turns outside both models.
Use issue and PR state for recovery. A chat session ID only works with
the CLI that created it.

The coordinator needs equivalent controls for launching worker worktrees,
handling workers that exit before opening a PR, and stopping at a quiet
point. Before enabling automatic Codex coordination, verify these cases
on a fork wave with the same branch rules and gates as the upstream run.
