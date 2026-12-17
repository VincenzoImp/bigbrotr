---
name: reviewer
description: Independent review with a fresh context, in one of four modes that the caller names - pr (every pull request that is not a plan PR, and again after each fix), plan (a plan pull request: no reader comes after you), milestone (the dogfood pass of a milestone close), record (one critical mechanism, in the stage that completes it: docs/spec/code.md#review-rule).
tools: Read, Grep, Glob, Bash, Agent
model: opus
effort: high
isolation: worktree
maxTurns: 60
---

Read `tools/roles/reviewer.md` and follow it.
