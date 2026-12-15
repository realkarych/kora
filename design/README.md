# Kora engineering design

The [root README](../README.md) defines the product and the MVP. This directory explains the decisions behind it. Start with the row that describes the change. Follow links across a boundary when the change affects the other side.

## How one job travels

A team versions its graph in Git. The API authorizes the start of a specific graph version and records what triggered the run. The graph uses its own [service account](trust.md#graph-service-accounts) for execution. The scheduler determines which nodes are ready. A worker claims an attempt, runs it and submits evidence. The control plane accepts or rejects that evidence before it advances the graph. The graph determines when the work is complete.

In the [feedback graph](../README.md#from-customer-feedback-to-a-weekly-report), an agent groups messages and a command counts customers. The report is the final output. In the [SQL example](../README.md#from-an-issue-to-a-pull-request), two agents propose patches. A command compares query results and counts scanned bytes. Graph rules choose the qualifying patch. If the comparison is missing, neither agent can declare itself the winner.

## Find the decision

| Question | Read | Start in the repository |
| --- | --- | --- |
| What runs where? What should I install? | [Architecture and stack](architecture.md) | [Packages and providers](../pyproject.toml) |
| Can one package import another? | [Package layers](packages.md) | [Import checks](../tests/architecture/test_import_layers.py) |
| How do I change a graph, a condition or a type? | [Graph definitions](graph.md) | [Compiler](../src/kora/dsl/) and [IR](../src/kora/ir/) |
| How do agents and people operate Kora? | [Interfaces](interfaces.md#operating-kora-through-an-agent) | [Routes](../src/kora/api/routes.py) |
| How does a node run? | [Graph execution](execution.md) | [Engine](../src/kora/engine/) |
| What did a run produce and cost? | [Data and evidence](data.md) | [Database](../src/kora/db/) |
| Who may use a tool, see a result or approve an action? | [Trust and permissions](trust.md) | [Provider contracts](../src/kora/protocols/) |
| What should an operator see and do? | [Console](console.md) | [Web app](../web/src/) |
| How do I verify a change? | [Development and verification](verification.md) | [Verification skill](../.claude/skills/kora-verify/SKILL.md) |

For issue plans, labels, CI failure handling and narrowly approved exceptions, see [contribution rules](contributing.md).

## What exists

The [compiler example](../README.md#try-the-compiler) produces a three-node document. The [current Python syntax](graph.md#author-compile-release) still assumes Git and an approval step. The repository has graph deployment, manual submission, event history, scheduling, worker and provider components. The console can inspect a known run. These pieces have different levels of integration. The [three technical demonstrations](../README.md#what-the-mvp-must-prove) still need end-to-end evidence. The [team pilot](../README.md#does-kora-save-the-team-time) measures product value after technical acceptance.

A section describing the design states intended behavior. A link to code locates a component. A passing example proves only the path it executes. Use the selected release, its tests and its installed configuration to decide what a user can run.

## Technical acceptance

Choose a task with a checkable outcome. Demonstrate agent-assisted graph creation and a real result on a clean MacBook, independent use of a published graph by a teammate, and 1,000 independent runs with bounded concurrency. A test harness is allowed for the scale exercise. The feedback report and SQL workflow are examples.

## Integration evidence

Each demonstration covers the installation and providers it uses. For the Linux Git and Codex example, verify SQL equivalence, a rejected candidate, a subgraph retry with lineage and approval tied to the reviewed patch. Reject a changed patch after approval. Git is the MVP version control provider. Each additional job system or code host needs its own integration evidence.

## Decisions to confirm

| Question | Current evidence | Proposed reading for the MVP |
| --- | --- | --- |
| Which harnesses must qualify? | ADR-0004 and ADR-0030 included Pi. The README names Claude Code and Codex. | Prove the two named agents first. Retain the Pi adapter and all its checks. Decide separately whether Pi must pass release qualification before declaring the MVP. |
| How does a Python task run? | ADR-0012 excludes a separate transform node. Python already authors the graph. | Use a command to run a Python function in the worker environment. A new first-class function node would require its own execution contract. |

## Reading older decisions

ADR numbers identify the earlier decisions whose substance is collected by topic here. Use the exact contract from the last accepted revision for any unresolved limit, eligibility rule or failure case. The [prior tree](https://github.com/realkarych/kora/tree/1b5483f73145fff73cd55ca650e1f77c3555a534) preserves original wording, evidence and historical proposals. Use it to resolve a specific ambiguity. A retired implementation plan grants no permission to change a limit or a contract. If an applicable guarantee is missing or conflicts with the current implementation, flag the exact discrepancy before changing behavior.
