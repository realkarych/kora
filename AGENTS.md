# Working on Kora

[README](README.md) defines the product. Use the [design index](design/README.md) to find the contracts that govern the change. Check the actual code and tests before assuming a feature exists.

## Decisions

Own the requested outcome through implementation and verification. Choose the technical details. Ask an owner (`realkarych` or `klukashka`) before changing product scope, architecture, public contracts, trust boundaries, persisted formats, supported platforms or verification policy. Raise conflicts between code and the agreed design. Use extra agents only for a specific need.

## Git worktrees for agents

- Keep the main checkout on `master`. Use it for read-only inspection, the [pre-merge base check](design/contributing.md#merging-into-master) and fast-forward updates from `origin/master` when clean. Never switch branches, edit files or commit there. Leave existing changes alone.
- Every agent and subagent making changes must have its own Git worktree and task branch. Check `git worktree list` first. Reuse a worktree already assigned to you for this task, including one created by your platform.
- If you need a new worktree, run `git fetch origin master`, create the parent directory and use `git worktree add` to create `~/src/worktrees/kora/<short-name>` on a new branch from `origin/master`.
- Make all edits, run tests and commit in the task worktree. If setup fails, resolve the blocker before editing.

## Issues and pull requests

Deliver one coherent result per squash PR to `master`. Merge when authorized and verified. Use an issue for backlog or coordination. Follow the [contribution guide](design/contributing.md) when preparing a PR. Write repository content in English and update the affected design with the change.

## Code

- Keep business logic in the [HTTP API](design/interfaces.md). Ship matching CLI and MCP operations and parity tests. Keep clients thin.
- Respect [package boundaries](design/architecture.md#import-boundaries). Use `uv` and `pnpm`. Justify new dependencies and commit the lockfiles those tools produce.
- Keep types precise. Confine `Any` to an untyped library boundary and narrow it immediately. Validate external inputs at the owning boundary. Preserve authorization, integrity, capacity and recovery checks.
- No comments in hand-written source, including inline tool directives. Executable shebangs are allowed. Reserve docstrings for public interfaces.
- Handle errors specifically. Keep [diagnostics](design/trust.md#diagnostics) structured, bounded and free of sensitive content. Preserve clean CLI and MCP output.

## Testing

Write distinct Arrange, Act and Assert phases in order, separated by blank lines. Cover real behavior and regressions. Use deterministic synchronization. Test success, failure, cancellation and resource release where relevant. Follow the [verification guide](design/verification.md) for checks and external test boundaries.

## Review

Self-check editorial work and small low-risk fixes. For other changes get one independent review of the finished result. Add a specialist only for a concrete risk. Check correctness, unnecessary complexity and missing requirements. Recheck affected findings after fixes. Review proposed rules against the trusted base. Never weaken checks to make a failure disappear.
