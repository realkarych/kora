# Kora engineering design

The [root README](../README.md) defines the product. This document defines MVP technical acceptance, the team pilot, and the engineering decisions behind them. Start with the row that describes the change. Follow links across a boundary when the change affects the other side.

## How one job travels

A team versions its graph in Git. The API authorizes the start of a specific graph version and records what triggered the run. The graph uses its own [service account](trust.md#graph-service-accounts) for execution. The scheduler determines which nodes are ready. A worker claims an attempt, runs it and submits evidence. The control plane accepts or rejects that evidence before it advances the graph. The graph determines when the work is complete.

In the [weekly report](../examples/weekly-report/graph.py), an agent groups messages and a command counts distinct customers. In the [planned flaky-test repair workflow](evals.md#planned-git-flaky-test-workflow), an agent edits a checkout without remote push access, a command verifies the patch and approval binds to the exact diff and check digest. When multiple candidates compete, graph rules choose the qualifying patch; if verification is missing, neither agent can declare itself the winner.

## Find the decision

| Question | Read | Start in the repository |
| --- | --- | --- |
| What runs where? What should I install? | [Architecture and stack](architecture.md) | [Packages and providers](../pyproject.toml) |
| How do I install, upgrade or publish Kora? | [Packages and releases](releases.md) | [Build](../.github/workflows/packages.yml) and [publish](../.github/workflows/publish.yml) |
| Can one package import another? | [Import boundaries](architecture.md#import-boundaries) | [Import checks](../tests/architecture/test_import_layers.py) |
| How do I change a graph, a condition or a type? | [Graph definitions](graph.md) | [Compiler](../src/kora/dsl/) and [IR](../src/kora/ir/) |
| How do agents and people operate Kora? | [Interfaces](interfaces.md#operating-kora-through-an-agent) | [Routes](../src/kora/api/routes.py) |
| How does a node run? | [Graph execution](execution.md) | [Engine](../src/kora/engine/) |
| How can an agent edit and test a project? | [Personal coding](graph.md#work-on-a-trusted-project) and [local access](trust.md#trusted-personal-coding) | [Worktree preparation](../src/kora/standalone/personal_repositories.py) |
| What did a run produce and cost? | [Data and evidence](data.md) | [Database](../src/kora/db/) |
| Who may use a tool, see a result or approve an action? | [Trust and permissions](trust.md) | [Provider contracts](../src/kora/protocols/) |
| What should an operator see and do? | [Console](console.md) | [Web app](../web/src/) |
| How do skills, MCPs, evals and DSL authoring evolve? | [Capabilities, evals and authoring](evals.md) | [DSL](../src/kora/dsl/) and [IR schema](../knowledge/specs/ir.schema.json) |
| How do I verify a change? | [Development and verification](verification.md) | [Continuous integration](../.github/workflows/ci.yml) |

For pull requests, CI failures and narrow code exceptions, see [contribution rules](contributing.md).

## What exists

The [compiler](graph.md#author-compile-release) accepts a single Claude Code, Codex or Pi step, the [Codex and Python report](../examples/weekly-report/graph.py), the [branching request matcher](../examples/match-request/graph.py), the [two-agent comparison](../examples/compare-matches/graph.py), the [CI triage chain](../examples/ci-triage/graph.py) and the approval example. You can [compare saved runs](evals.md#compare-saved-runs) across versions without starting new runs. The [recorded team stand](evals.md#paired-staging-evaluations) runs fresh pairs for a protected support classifier and supports [one synthetic experiment](experiments.md) before a manual release decision. Graph deployment, manual submission and scheduling can deliver [distinct inputs to a worker](../tests/api/test_parameter_claim.py) for one version. The [console](console.md#current-surface) supports published graph launches, namespace run and target discovery, event and cost inspection, run/attempt artifacts and lineage, revision-bound run cancellation, draft action status, unbound Inbox reviews and optional commit-bound reviews over configured HTTPS team OIDC origins.

The [personal Claude Code checks](verification.md#personal-claude-code) use offline CLI streams. Automated and local verification covers the macOS personal installation with live Codex (`0.179.0`) and Pi (`1.10.0`), the 1,000-run bounded-concurrency scale measurement (`tests/measurements/test_independent_runs.py`), isolated team PostgreSQL/S3 storage (`deploy/team/check.sh`), CA-verified `deploy/team-server` Compose health, opt-in `runtime.docker` HTTPS worker wiring, [offline Docker execution on Linux](verification.md#docker-team-execution-on-linux), [installed team Codex and Pi checks](verification.md#installed-team-agents-with-local-responses), ordinary subgraph retries and lineage, and the local SQL/Git bound-approval and draft-PR reconciliation fixture (`tests/e2e/test_flagship_sql_orders.py`).

The [installed team release](verification.md#team-release-in-chromium) and [Inbox checks](verification.md#team-inbox-in-chromium) passed in Chromium on Linux arm64 using SQLite and PostgreSQL. The tests use signed local OIDC replies and a recorded supervisor. The original commit-bound check used a separate fixture. The [current check](../tests/team_authorization/installed_bound_inbox.py) exercises the [stock team server opt-in](architecture.md#opting-in-to-commit-reviews) with a trusted wait and a local bare Git repository.

Clean-MacBook and independent deployed-team walkthroughs, Git candidate generation and Docker session transfer on stock `serve-team` and live external GitHub/OIDC provider qualification remain open for [technical demonstrations](#what-the-mvp-must-prove). The [team pilot](#does-kora-save-the-team-time) measures product value after technical acceptance.

A section describing the design states intended behavior. A link to code locates a component. A passing example proves only the path it executes. Use the selected release, its tests and its installed configuration to decide what a user can run.

## Technical acceptance

Choose a task with a checkable outcome. Demonstrate agent-assisted graph creation and a real result on a clean MacBook, independent use of a published graph by a teammate, and 1,000 independent runs with bounded concurrency. A test harness is allowed for the scale exercise. The feedback report and SQL workflow are examples.

## What the MVP must prove

### Personal use

On a clean MacBook, install Kora and ask an agent to create a graph for a real task. Run it with a real agent, open the saved result and check it against the task's success criteria.

### Team use

Publish a version of the graph from Git. A teammate finds that release in the console, runs it with a new input and inspects the result without help from the author.

### Scale

Submit 1,000 independent runs of one graph version, one per target. Verify that concurrent work stays within the configured limits and available worker capacity. A failure in one run leaves the others and their results intact. A test harness can supply the agent responses for this exercise.

## Does Kora save the team time?

After technical acceptance, run a pilot with 20 to 30 comparable tasks from the team's backlog. Split them between Kora and the current process. Apply the same quality checks and performance targets to both groups.

Measure human time per accepted result, including time spent building and maintaining the graph, reviewing outputs and fixing mistakes. Compare acceptance rates, regressions and agent spend. The pilot succeeds if human effort falls, quality and acceptance hold up, and spend stays within the team's budget.

## Integration evidence

The MVP requires [Claude Code, Codex and Pi](architecture.md#provider-choices). Each harness must pass its applicable checks. Each demonstration covers the installation and providers it uses.

For the Linux Git and Codex example, verify SQL equivalence, a rejected candidate, a subgraph retry with lineage and approval tied to the reviewed patch. Reject a changed patch after approval. Git is the MVP version control provider. Each additional job system or code host needs its own integration evidence.

## Reading older decisions

ADR numbers identify the earlier decisions whose substance is collected by topic here. For an omitted limit, eligibility rule, verification obligation or failure case, the last accepted contract still applies unless an approved decision changes it. The [prior tree](https://github.com/realkarych/kora/tree/1b5483f73145fff73cd55ca650e1f77c3555a534) preserves original wording, evidence and historical proposals. Use it to resolve a specific ambiguity. A retired implementation plan grants no permission to change a limit or a contract. If an applicable guarantee is missing or conflicts with the current implementation, flag the exact discrepancy before changing behavior.
