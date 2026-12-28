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
| How do I change a graph, a condition or a type? | [Graph definitions](graph.md) | [Compiler](../src/kora/graph/) and [IR](../src/kora/ir/) |
| How do agents and people operate Kora? | [Interfaces](interfaces.md#operating-kora-through-an-agent) | [Routes](../src/kora/api/routes.py) |
| How does a node run? | [Graph execution](execution.md) | [Engine](../src/kora/engine/) |
| How do I connect Team users and workers? | [Team tokens](console.md#managing-team-access-tokens) and [HTTPS worker](interfaces.md#team-server-and-decoupled-worker) | [Compose deployment](../deploy/team-server/README.md) and [worker loop](../src/kora/standalone/team_http_worker_loop.py) |
| How can an agent edit and test a project? | [Coding](graph.md#work-on-a-trusted-project) and [project registration](interfaces.md#trusted-project-registration) | [Worktree preparation](../src/kora/standalone/personal_repositories.py) |
| What did a run produce and cost? | [Data and evidence](data.md) | [Database](../src/kora/db/) |
| Who may use a tool, see a result or approve an action? | [Trust and permissions](trust.md) | [Provider contracts](../src/kora/protocols/) |
| What should an operator see and do? | [Console](console.md) | [Web app](../web/src/) |
| How do skills, MCPs, evals and DSL authoring evolve? | [Capabilities, evals and authoring](evals.md) | [Graph declarations](../src/kora/graph/) and [IR schema](../knowledge/specs/ir.schema.json) |
| How can a checked result reach a service? | [Custom publishers](custom-publishers.md) | [Offline adapters](../src/kora/plugins/publisher/offline.py) |
| How do I verify a change? | [Development and verification](verification.md) | [Continuous integration](../.github/workflows/ci.yml) |

For pull requests, CI failures and narrow code exceptions, see [contribution rules](contributing.md).

## What exists

Start with the [task catalog](../examples/README.md). The [offline checkout example](../examples/flaky-test/README.md) reproduces a race on fixed event schedules and checks a bounded proposal. The [diagnosis exercise](evals.md#rehearse-a-ci-diagnosis-change-offline) compares individual cases and the [improvement graph](evals.md#propose-one-ci-prompt-change-for-review) separates suggesting a change from reviewing it. These exercises require no GitHub connection.

Personal installations and [Team servers with a local worker](interfaces.md#team-server-and-decoupled-worker) run the same [bounded DAGs](graph.md#compose-personal-graphs). The limit of 32 nodes includes all possible subgraph iterations. Combine branches, joins, `node.transform` operations, the pinned `feedback_report` command and [retries](../docs/src/content/docs/retries.md) on eligible steps. Examples include a [weekly report](../examples/weekly-report/graph.py), [branching matcher](../examples/match-request/graph.py), [two-agent comparison](../examples/compare-matches/graph.py) and [CI triage chain](../examples/ci-triage/graph.py).

Each `node.agent` uses the installation's Claude Code, Codex or Pi harness. A fresh attempt gets private scratch space or a worktree at a registered `repo` and `rev` with optional committed `images`, `skills` and explicitly permitted `mcp`. Team operators set `KORA_TEAM_REPOSITORIES` on the server and worker, with `KORA_REPOSITORIES` as the fallback. Only the worker needs the checkout. [Schedules](../docs/src/content/docs/automation.md) pin a version. [Signed webhooks](../docs/src/content/docs/webhooks.md) use the current default and require `KORA_TEAM_WEBHOOK_SECRETS` on the OIDC-enabled server.

The [Compose stack](../deploy/team-server/docker-compose.yml) runs `kora serve-team` and `kora worker --runtime local` with verified HTTPS. The server holds PostgreSQL and S3 credentials. The worker registers with a service token, runs built-in commands and uses separately provisioned executables and a provider key for agent work. For the separate [single-agent Docker runtime](architecture.md#opting-in-to-a-docker-worker), configure `KORA_TEAM_DOCKER_CONFIG` on the server and supply the matching file with `--docker-config` on the worker.

After direct OIDC sign-in, **Your session → Access tokens** in the [Team Console](console.md#managing-team-access-tokens) lets users create, list and revoke their own eight-hour CLI and MCP tokens. Each secret appears once. The [console](console.md#current-surface) supports published graph launches, run and target discovery, events, costs, attempt traces, artifacts, lineage, cancellation, draft action status, Inbox reviews and optional commit-bound reviews.

Start with [run review](run-review.md) for task waits, assessments, recorded comparisons and recurring causes. You can [compare saved runs](evals.md#compare-saved-runs) across versions without starting new runs. The [recorded team stand](evals.md#paired-staging-evaluations) runs fresh pairs for a protected support classifier and supports [one synthetic experiment](experiments.md) before a manual release decision. Graph deployment, manual submission and scheduling can deliver [distinct inputs to a worker](../tests/api/test_parameter_claim.py) for one version.

The [personal Claude Code checks](verification.md#personal-claude-code) cover the pinned 2.1.302 installer and offline CLI streams. Live classification, feedback, weekly reporting and coding checks require separate authorization. The [Docker check](verification.md#docker-team-execution-on-linux) includes a Linux ARM64 Claude Code profile with a local Messages peer. Automated and local verification covers the macOS personal installation with live Codex (`0.179.0`) and Pi (`1.10.0`), the 1,000-run bounded-concurrency scale measurement (`tests/measurements/test_independent_runs.py`), isolated team PostgreSQL/S3 storage (`deploy/team/check.sh`), [local HTTPS worker execution](../tests/team_authorization/test_team_local_worker.py) using offline Claude Code, Codex and Pi peers, Compose registration on both HTTPS listeners and a stored result with offline Pi, opt-in `runtime.docker` HTTPS worker wiring, [offline Docker execution on Linux](verification.md#docker-team-execution-on-linux), [installed team Claude Code, Codex and Pi checks](verification.md#installed-team-agents-with-local-responses), ordinary subgraph retries and lineage, and the local SQL/Git bound-approval and draft-PR reconciliation fixture (`tests/e2e/test_flagship_sql_orders.py`).

The [installed team release](verification.md#team-release-in-chromium) and [Inbox checks](verification.md#team-inbox-in-chromium) passed in Chromium on Linux arm64 using SQLite and PostgreSQL. The tests use signed local OIDC replies and a recorded supervisor. The original commit-bound check used a separate fixture. The [current check](../tests/team_authorization/installed_bound_inbox.py) exercises the [stock team server opt-in](architecture.md#opting-in-to-commit-reviews) with a trusted wait and a local bare Git repository.

Clean-MacBook and independent deployed-team walkthroughs, Git candidate generation, native Docker session transfer with the stock deployment and live external provider qualification remain open for [technical demonstrations](#what-the-mvp-must-prove). The [team pilot](#does-kora-save-the-team-time) measures product value after technical acceptance.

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

For Kora's own backlog, the [dogfooding examples](../examples/dogfooding/README.md) cover CI triage and small contract repairs. Calibrate on 4–6 pairs before measuring 12 new pairs. Keep rehearsals and calibration results separate from pilot evidence.

The [pilot worksheet](../examples/outcomes/README.md) uses 12 pairs, a seven-day acceptance window and 14 days of observation after each merge. Measure human time per accepted result, including time spent building and maintaining the graph, reviewing outputs and fixing mistakes. Compare acceptance rates, regressions and agent spend. The pilot succeeds if human effort falls, quality and acceptance hold up, and spend stays within the team's budget.

## Integration evidence

The MVP requires [Claude Code, Codex and Pi](architecture.md#provider-choices). Each harness must pass its applicable checks. Each demonstration covers the installation and providers it uses.

For the Linux Git and Codex example, verify SQL equivalence, a rejected candidate, a subgraph retry with lineage and approval tied to the reviewed patch. Reject a changed patch after approval. Git is the MVP version control provider. Each additional job system or code host needs its own integration evidence.

## Reading older decisions

ADR numbers identify the earlier decisions whose substance is collected by topic here. For an omitted limit, eligibility rule, verification obligation or failure case, the last accepted contract still applies unless an approved decision changes it. The [prior tree](https://github.com/realkarych/kora/tree/1b5483f73145fff73cd55ca650e1f77c3555a534) preserves original wording, evidence and historical proposals. Use it to resolve a specific ambiguity. A retired implementation plan grants no permission to change a limit or a contract. If an applicable guarantee is missing or conflicts with the current implementation, flag the exact discrepancy before changing behavior.
