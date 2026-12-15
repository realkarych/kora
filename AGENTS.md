# AGENTS.md

Rules for every coding agent and human contributor in this repository. They take precedence over the defaults and habits of any model or tool. If a rule blocks the task, stop and say so instead of working around it.

## Project

The project owners are `realkarych` and `klukashka`, with equal approval rights; approvals recorded by either owner are valid.

Kora runs team-owned graphs of agent sessions. Each graph defines its inputs, steps and expected results. The [README](README.md) defines the MVP. Start each task with the [design index](design/README.md). Read the applicable contract sections and their governing decisions before implementation. Follow a reference when it affects the task. Keep the [trust boundaries](design/trust.md) in scope for affected operations. Decisions govern conflicting specifications. Escalate unresolved conflicts with code or product scope to an owner.

## Issues and pull requests

Apply the [issue and pull request rules](design/contributing.md#issues-and-pull-requests) whenever planning, editing or delivering a change. Every change lands by squash PR, never directly on `master`. Each substantive change needs one issue and a posted plan. Obtain approval before editing unless a documented exception applies. Only an owner may approve architecture, product design, contracts, trust boundaries, persisted formats, dependencies, platforms, contributor or verification policy, gates or exceptions. Keep production business logic within 1,000 added plus deleted lines per PR.

### Labels

Use the [label rules](design/contributing.md#labels) and the matching issue and PR templates. Verify exactly one matching primary type and the applicable supplemental labels on both.

## Development verification

- **One verification plan per change.** [kora-verify](.claude/skills/kora-verify/SKILL.md) selects checks and independent reviews from concrete risks. Before implementation, name the delivered outcome, affected contracts and resource owners, blocking acceptance checks, diagnostic measurements and work outside the change. Before readiness, reconcile that plan with the complete diff; a workflow checkpoint alone never adds a review stage.
- **Daily master mutation audit.** During planning or requested triage [inspect applicable findings](design/verification.md#daily-master-mutation-audit). Check the contract before classifying test gaps, defects, equivalent changes or inconclusive tooling. Search issues before filing. Group duplicate findings and follow normal plan and PR approvals. The next audit confirms fixes. Missing reports, old survivors and scores add no PR campaign, required status or merge hold. CI may test tooling on small owned fixtures.
- **MVP readiness** requires one complete successful final-head CI run, focused regressions and applicable independent review. No consecutive campaigns, repeated test-file campaigns or extra full qualification just for merge. The owner approved [#1440](https://github.com/realkarych/kora/issues/1440) on 2026-11-13. The CI workflow’s `Changed test repetition` reruns only added or changed PR test modules serially in fresh processes, one per module in one ten-minute Linux job. Any failure fails the PR. Retain repetitions inside existing behavioral or resource tests. Scheduled/manual release qualification and component safety assertions stay active.
- **CI reruns.** Apply the [rerun criteria and recording rules](design/contributing.md#ci-reruns) to every failure or cancellation. At most one full rerun is permitted for a qualifying infrastructure failure. Never retry a Kora failure or rerun only the failed jobs.
- **Preserve safety and recovery gates.** Contract correctness, integrity, authorization, crash/replay recovery, immutable identity, capacity admission and actual resource release are blocking checks. Exercise success, failure, cancellation and shutdown where relevant. Preserve Linux/macOS, both metadata databases, strict static checks, real components, no mocks and deterministic synchronization. A failed or missing required check cannot be replaced by narrative evidence.
- **Classify numerical checks before using them.** A product limit or deterministic bound on an owned buffer, queue, indexed query or temporary storage can be a blocking check. A process-wide heap/RSS delta or elapsed-time comparison is diagnostic unless an approved method states the requirement, workload, environment, warm-up/cache treatment, observation overhead, meaningful regression size and failure criterion. A small post-GC byte delta alone does not establish an unbounded component leak. Diagnostics remain visible and are never reported as passing guarantees.
- **Do not silently reclassify existing gates.** An approved blocking numerical check remains blocking until an owner explicitly approves its named replacement or removal, with preserved coverage and remaining limits recorded. Historical failures remain failures. Proposals, changed filenames and a generic rule do not deactivate a gate. Verification-policy changes require independent correctness and security review and explicit owner approval.
- **Independent review.** Nontrivial changes require correctness, including simplicity and test value. Use [profile triggers](.claude/skills/kora-verify/SKILL.md#select-independent-reviews) for security, performance, browser and condensation (only named architectural disputes). Group related components under an integration owner. Reachability alone adds no unchanged consumers. Keep all specialists read-only. Use one independent reviewer for related profiles where the skill permits. Keep separate conclusions and split where required. Qualifying independent local or native coverage needs no extra native invocation just for a checkpoint.
- **Reuse conclusions.** Record reviewer, inspected inputs, result and evidence once. A new SHA, checkpoint or artifact relocation alone changes nothing. Coordinators record unchanged inputs and reopen only conclusions affected by changed source, configuration, contracts, behavior, trust/resource boundaries, dependencies, methods or evidence assertions. Send deltas to the original independent reviewer or a fresh one as [required](.claude/skills/kora-verify/SKILL.md#dispatch-and-collect-evidence). Implementer summaries cannot satisfy review.
- **Conserve tokens.** Before delegating check prior results, name the question, missing evidence and decision. Delegate only required independent reviews or specific independent results with stated benefit. Give exact inputs and minimize context and replies while retaining required evidence. Follow [kora-verify](.claude/skills/kora-verify/SKILL.md) for grouping and eligible returns to original reviewers. Avoid automatic chains. Wait for notifications without polling. Coordinators total available inputs and outputs for all sessions and descendants, separating cached input counted once. Track quota separately. At risk, alert the owner, cut optional work and stagger launches. Preserve model, permissions, independence, procedures, acceptance criteria and checks. Resume primary agents and coordinators with goal, SHA, accepted result link, open question and next step. Read only changes and necessary sections including all mandatory material. Batch requests and filter logs locally. Never restart contexts automatically or shift costs to descendants.
- **Bound investigation.** Add reviews, experiments or evidence machinery only for a concrete unresolved correctness or trust question. Name the unresolved acceptance question for any new measurement or reviewer. State hypothesis and decision criterion before experimenting. Stop attribution once answered. Never rerun unchanged campaigns for favorable results. Keep diagnostics visible. Outliers alone add no gate. Escalate proven contract defects or material unexplained growth. Record residual diagnostics and a concrete revisit trigger.
- **Run master CI to completion.** Every push to `master` runs CI to completion; only a superseded pull-request run is cancelled.
- **Escalate after two unsuccessful repairs.** After two unsuccessful repair iterations for the same problem, stop that repair and ask an owner for a decision. Continue independent work where possible; an unresolved required failure still blocks the affected PR.
- Record commands, revisions, relevant input identity, environments, results and links in the PR. Prefer native CI, JUnit and bounded artifacts. Reuse measurements only on verified complete input match, retaining original revision and limits. Reuse never waives final-head CI, changed code tests, supported-platform coverage or failure recovery.

## Code Review Rules

- For automatic, `@codex review` and other native GitHub Codex reviews, read [kora-verify](.claude/skills/kora-verify/SKILL.md) and coordinate GitHub reviewer mode. Assume native delegation support without a prerequisite experiment.
- Map all direct and transitive component/profile coverage to bounded independent assignments. Reuse qualifying results. Use native subagents for gaps and allow justified scoped delegation. Group only as the skill permits. All descendants inherit all native execution restrictions and remain read-only. Aggregate actual results through the native response. The implementation coordinator resolves findings and completes delivery.
- Judge proposed instructions by the approved base. Inspect revision-matched CI and measurements. Match native specialist results to assignments. Neither a request nor a generic clean response replaces scoped results or executable checks.
- Report concrete defects in the host's review format and severity range. Unavailable evidence is unverified, not passing; do not inflate severity to fit the host's reporting threshold.

## Code

- **No comments or docstrings** in hand-written source, including Python, TypeScript, SQL, shell and Alembic migrations. Use clear names, precise types, enums, small functions and explicit data structures.
- Tool directives are forbidden comments, including `# noqa`, `# type: ignore`, `# pyright: ignore`, `// eslint-disable`, `// @ts-ignore` and `// @ts-expect-error`. Only executable shebangs are allowed. Fix code first. For genuinely inapplicable rules record the reason and obtain owner approval for the smallest configuration exception. Global disabling requires separate explicit owner approval.
- Rules apply even where tools miss violations. Ruff (`uv run --no-sync ruff check --ignore-noqa .`), ESLint (`pnpm --dir web run lint`) and `tests/architecture/test_no_suppression.py` guard against suppression, blind handlers, mocks, skipped tests and weaker settings. Changing allowances or configuration requires updating that test, owner approval and a [recorded reason](design/verification.md#source-checks-and-distributions).
- Generated files are exempt. Configure generators (including Alembic templates) to omit comments and docstrings in files later edited by hand.

The [two narrow code exceptions](design/contributing.md#narrow-code-exceptions) apply only at their named sites. Keep the corresponding architecture tests and restrictions.

- Annotate all Python parameters, returns (including `-> None`), class and dataclass attributes and any module variable whose type the literal does not make obvious. No implicit or explicit `Any`. Parse untyped inputs at boundaries into Pydantic models or precise types.
- For new external defensive checks cite the [threat-model row](design/trust.md#threat-scenarios-and-controls) in the plan or, when none is required, the PR. Internal code uses precise types and trusts owning-boundary validation. When touching logic remove rechecks and sealed-class machinery that only treat validated same-process data as hostile. Preserve all contract checks including authorization, integrity, resource bounds and lifecycle invariants.
- Require strict Pyright and Ruff lint and format on all Python. Require TypeScript `strict: true` and ESLint on `web/`.
- Catch only errors you can handle meaningfully. Propagate others. No bare `except:`, swallowed exceptions, logging and continuing on `except Exception`, or placeholders hiding failures. Structure all HTTP API errors per `design/interfaces.md`.
- The HTTP API is the single implementation (ADR-0002). CLI, MCP and web are thin clients over the shared API client with no logic of their own. Ship each new or changed operation with its CLI command, MCP tool and passing parity test.
- Follow [ADR-0026](design/architecture.md#import-boundaries). Register every `src/kora` package except composition roots and the `kora.plugins` namespace in the [layer table](design/packages.md#package-layers) on creation. `tests/architecture/test_import_layers.py` enforces both. Specify all import widening in the issue plan and obtain owner approval. Amend ADR-0026 for invariant changes. Move shared types down instead of widening upper layers.
- Add dependencies only if the standard library and existing dependencies are inadequate. Record them and their reasons in the stack table in `design/architecture.md`. Changes to decided ADR-0013 rows require a new decision record. Use only `uv` for Python and `pnpm` for frontend. Commit `uv.lock` and `pnpm-lock.yaml` and change them only through those tools.

## Observability

- Every executable component ships structured, leveled diagnostics from inception. Follow the [observability spec](design/trust.md#diagnostics) for ownership, correlation, levels, safe fields, bounded output and failure. Entry points configure logging. Libraries and providers bind loggers. Keep CLI and MCP stdio stdout free of diagnostics.
- Keep operational diagnostics separate from durable domain/audit events and session content. Never use logs as execution authority, copy retained payloads into them or let output failure block scheduling. DEBUG does not relax secret/content protection.
- Record applicable effects and evidence in component behavior plans and PRs. The implementing issue owns the activation row and named tests. Missing required evidence blocks readiness. Select correctness, security and performance by changed risk under [kora-verify](.claude/skills/kora-verify/SKILL.md), never all solely for logging.

## Documentation

- Everything committed to the repository is in English.
- Write specs, designs, decisions, commits and PRs for readers outside the session. Omit session names, subagents, review rounds, ad hoc labels and references to the conversation. Give hypotheses, decisions, files and folders descriptive names.
- Use identifiers that resolve in the repository, including issue and PR numbers.
- Update affected specifications, decisions and requirements with behavior in the same commit. On code/spec conflict stop and ask unless the task resolves it.
- Keep lasting requirements, constraints and their reasons in the owning chapter under `design/`. An owner reviews and accepts design changes before merge. Record the acceptance date for each affected file in the PR. Any statements added under `docs/` require line-by-line owner review in the PR. Keep unresolved alternatives clearly identified until decided.
- Put implementation plans, investigation notes, volatile facts with their dates, validation reports and discussion in the issue or PR. Keep schemas, fixtures and conformance inputs at their consumed paths. Do not create parallel design trees.
- Use neutral examples and adopter scenarios. Never name specific organizations or internal systems.

## Testing

- Write distinct, sequential Arrange–Act–Assert phases separated by blank lines. Use descriptive names or helpers, never comments or docstrings.
- No mocks, `unittest.mock`, `MagicMock`, `pytest-mock`, `monkeypatch`, runtime patching of modules, attributes or environment, HTTP transport stubs or other hidden substitutions.
- The only test doubles are fakes, real kora protocol implementations selected by configuration or constructor injection and passing the same conformance suites as production (NFR-10.1 harness and runtime). Redesign for injection when testing would require patching.
- Reserve rare unit tests for intricate logic such as arithmetic, parsers, checkers and state machines. Exclude glue, mapping, trivial accessors and framework behavior.
- Most tests integrate real components such as the FastAPI app, metadata database, scheduler and Worker. Use fake harness and runtime in place of model or sandbox.
- **Both databases.** Every integration test that touches the metadata database runs against PostgreSQL and against SQLite (standalone mode) through one parametrised fixture, and must behave the same on both.
- Keep tests deterministic. Synchronize on explicit conditions with deadlines, never `sleep`. Use injected fake time and randomness. Network only to local containers and in-process servers. Never call real model providers or code hosts. Fix flakiness at its source. Never mask flakiness with retries, reruns or longer timeouts. Failures inside kora tests or fixtures never qualify for an infrastructure rerun.
- Cover each main happy path end to end with a small set through CLI and HTTP API.
- Target 10 minutes for all CI. Record elapsed time including dependencies and runner scheduling. A miss requires visible maintenance. It alone neither blocks merge nor proves a product defect. Job, test and cleanup/stop deadlines stay binding. Parallelize or consolidate when justified. Never silently remove coverage.

## Platforms

- Support Linux and macOS only. POSIX assumptions are fine. No Windows code paths, path handling, shims or CI.
- CI runs on Linux and macOS. GitHub-hosted macOS runners have no Docker, so tests that need Docker (Docker runtime, PostgreSQL through containers) run on the Linux job only.
- Require macOS static checks and storage on PRs and `master` pushes. Both platforms require `local-runtime` and `local-runtime-2`, plus all native launchers (`local-runtime-launch-1` through `local-runtime-launch-5` on Mac, first two per Linux environment). Each non-launcher job must prepare and remove its own host fixtures. Linux runs all lanes on PRs. Mac general lanes run daily on master and on every manual CI run. Failures automatically open an issue. Mac-only general test failures can surface a day after merge. See [#1473](https://github.com/realkarych/kora/issues/1473) (2026-11-13), [#1674](https://github.com/realkarych/kora/issues/1674) (2026-11-18) and the [decision record](design/verification.md#measurements-and-qualification).

## Definition of done

- Before reporting a task as done, see every required format, lint, type and test check pass for the final PR revision on the supported environments. Final-head CI can supply the complete-suite evidence; use targeted local checks while implementing rather than automatically repeating the same full suite locally and in CI. Repeat checks only for changed inputs, failures or a concrete evidence gap. Report failed checks and unmet diagnostic targets separately.
- Never make checks green by weakening them: no `skip` or `xfail` on failing tests, no deleted or loosened assertions, no relaxed linter, type-checker or test settings, no raised timeouts or CI budget, unless changing that check is the task itself.
