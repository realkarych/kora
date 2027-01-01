---
title: "Python DSL reference"
description: "Find graph tools in kora.graph, use VS Code hints, and check imports, limits, supported graph types, and compiler errors."
sidebar:
  label: "Python DSL"
---

Write a graph in `graph.py` using the names from `kora.graph`. Kora reads a limited set of Python statements and compiles them to JSON without importing or running the file. The server checks this JSON, called the intermediate representation (IR), and never executes submitted Python.

Start with [the support classifier](./first-graph.md) or look up a particular task.

- [Schemas and Pydantic models](./schemas.md) for declaring `params` and `output_schema` with `BaseModel` or `Schema`
- [Nodes and built-in operations](./nodes.md) for `node.agent`, `node.transform`, `node.command`, and `feedback_report`
- [Data flow, branches, and joins](./data-flow.md) for passing data with `Input`, selecting a branch, and joining results
- [Retries and bounded subgraphs](./retries.md) for repeating one step with `Retry` or several with `@subgraph`

## File structure and static limits

A graph source file must be a regular `.py` file encoded in UTF-8 with no BOM, no NUL bytes, and no `# coding:` header.

| Limit | Value | Notes |
| --- | --- | --- |
| Source size | 64 KiB (65,536 bytes) | Checked before parsing |
| Python tokens | 1,024 tokens | Names, literals, punctuation, indents, and logical newlines, excluding comments and blank lines |
| Delimiter nesting | 16 levels | Combined depth of `()`, `[]`, and `{}` |
| Personal DAG nodes | 32 nodes | Includes wrapper plus every subgraph body node times `max_attempts` |
| Node input ports | 1 to 32 ports | Required per node in personal graphs |
| Agent or operation settings | 64 KiB | Size in canonical JSON |

Statements must appear in strict top-to-bottom order.

1. Unaliased `from ... import ...` lines.
2. Optional `BaseModel` class declarations, and optional `@subgraph` functions when `subgraph` is imported.
3. One synchronous, parameterless function decorated with `@Graph(...)`, with no return annotation or `-> None`.

The parser rejects Python control flow (`if`, `for`, `while`, `try`), arbitrary function calls, prefixed strings (`f"..."`, `r"..."`, `b"..."`), and backslash escapes inside string literals. Template markers such as `{{` and `}}` are rejected in literals. Use plain single-quoted, double-quoted, or triple-quoted strings.

## Allowed imports

Import each name from its module. The [support classifier](./first-graph.md) uses these Kora imports.

```python
from kora import Graph
from kora.graph import PARAMS, Input, Runtime, StructuredOutput, node
from kora.harness import Harness
```

If you use the offline compiler from source, follow the [Pylance setup instructions](./install.md#offline-compiler-on-macos-or-linux). Otherwise, in VS Code use **Python: Select Interpreter** to choose an environment with `kora` installed. Type `from kora.graph import` followed by a space and open suggestions to see the available names. Type `node.` to find steps. Type `Input(` to see the arguments `name` and `source`. Hover over `Input` or `node.agent` to read its public docstring.

For a fixed set of choices, use an enum. Type `Harness.` to see the choices, then use `harness=Harness.CLAUDE`, `harness=Harness.CODEX` or `harness=Harness.PI` on a personal service. Use the constant `PARAMS` for the run parameters. Keep your own names, paths, prompts, and conditions in quotes. Run `kora compile graph.py --format json` to check the whole graph.

The compiler accepts only the names below. Use one absolute `from` statement per module. You can wrap a long import in parentheses. The compiler rejects aliases, duplicate names, and wildcard imports. Write settings directly in the call that uses them.

| Module | Allowed symbols | When required |
| --- | --- | --- |
| `kora` | `Graph` | Decorate the graph function with `@Graph(...)` |
| `kora` | `harness` | Use qualified names such as `harness.Codex(...)` |
| `kora.graph` | `Graph`, `graph` | Equivalent decorators. Use the spelling you import, such as `@graph(...)` in the [CI example](./ci-tutorial.md). |
| `kora.graph` | `node`, `Runtime` | Every graph |
| `kora.graph` | `Input`, `PARAMS`, `StructuredOutput` | To pass inputs and name outputs. If you omit `outputs`, personal and Inbox agents default to `.summary`. |
| `kora.graph` | `select`, `optional`, `branch`, `Case` | To select fields and choose paths |
| `kora.graph` | `Project`, `Copy`, `Constant`, `Coalesce`, `Merge`, `MergeMode`, `CompareSets`, `PickWinner` | To build, combine, or compare results |
| `kora.graph` | `subgraph`, `FAIL_ATTEMPT`, `Export` | To repeat a subgraph and return its result |
| `kora.graph` | `Schema`, `Property`, `Dependency`, `JsonType` | To describe JSON directly |
| `kora.graph` | `CheckRule` | To verify a quote in a checked review |
| `kora.graph` | `Vcs`, `VcsRef`, `approval`, `ApprovalChannel`, `OnExpiry`, `ApprovalTarget`, `ApprovalBindings` | For Git approvals and candidate selection |
| `kora.graph` | `Harness` | Also available from `kora.harness` |
| `kora.harness` | `Harness`, `Codex`, `Claude`, `Pi` | To select or configure an agent |
| `kora.harness` | `GPT_5_4`, `GPT_6_SOL`, `CLAUDE_SONNET_5_5`, `LOW`, `MEDIUM`, `HIGH`, `XHIGH` | Optional model and effort constants |
| `kora.policy` | `Retry`, `RetryOn`, `TriggerRule` | To retry a step or join paths |
| `pydantic` | `BaseModel`, `Field`, `ConfigDict` | Optional, import only what models use |
| `typing` | `Literal`, `Optional` | Optional, import only what models use |

## Graph decorator and identifiers

The `@Graph(...)` decorator requires explicit keyword arguments.

| Profile or form | Required keywords | Optional keywords |
| --- | --- | --- |
| Personal graphs and team text-only graphs | `namespace`, `runtime=Runtime.LOCAL` | `params` |
| CLI approval (`walking-skeleton`, local Git) | `namespace`, `repo`, `rev`, `runtime=Runtime.LOCAL`, `vcs=Vcs.GIT` | None |
| Candidate selection (`sql_orders`) | `namespace`, `repo`, `rev`, `runtime=Runtime.LOCAL`, `vcs=Vcs.GIT` | `params` |

Graph function names, `namespace`, node IDs, port names, and `@subgraph` names follow the `NodeId` grammar `^[a-z][a-z0-9_]{0,63}$`. Node IDs and local variable bindings must be distinct within each scope. Reserved names (`approval`, `graph`, `node`, `__debug__`, imported symbols, and declared model or subgraph names) cannot be reused as variable, model, or graph names.

## Supported forms by deployment profile

`kora compile` checks the declaration statically. Run `kora preflight` against the target installation to check support. The Team column describes `kora worker --runtime local`. Docker has a separate single-agent profile.

| Shape | Personal | Team | Example |
| --- | --- | --- | --- |
| [Agent with a registered project](./coding.md) | Yes | Yes | [`local-coding`](https://github.com/realkarych/kora/blob/master/examples/local-coding/graph.py) |
| Single agent without a project | Claude Code, Codex or Pi | Claude Code, Codex or Pi | [`feedback`](https://github.com/realkarych/kora/blob/master/examples/feedback/graph.py), [`support-topic`](https://github.com/realkarych/kora/blob/master/examples/support-topic/graph.py) |
| General DAG (`agent`, `transform`, `branch`, `retry`, `@subgraph`) | Yes | Yes | [Multi-step tutorial](./graphs.md) |
| Fixed `feedback_report` forms (rank, branch, two-agent compare) | Yes | Yes | [`weekly-report`](https://github.com/realkarych/kora/blob/master/examples/weekly-report/graph.py), [`match-request`](https://github.com/realkarych/kora/blob/master/examples/match-request/graph.py), [`compare-matches`](https://github.com/realkarych/kora/blob/master/examples/compare-matches/graph.py) |
| Two-agent sequential chain | Yes | Yes | [`ci-triage`](https://github.com/realkarych/kora/blob/master/examples/ci-triage/graph.py) |
| Two-step Inbox review (`node.human_input`) | No | Yes | [`review`](https://github.com/realkarych/kora/blob/master/examples/review/graph.py) |
| Deterministic steps, event waits, evaluation and dry-run publication | Yes | No | [Personal extensions](./extensions.md) |
| Checked quote review (`node.check` + `node.human_input`) | No | Recorded Codex staging only | [`checked-review`](https://github.com/realkarych/kora/blob/master/examples/checked-review/graph.py) |
| CLI approval chain (`approval(channel=ApprovalChannel.CLI)` + `check.after(prepare)`) | No | No on stock `serve-team` | [`walking-skeleton`](https://github.com/realkarych/kora/blob/master/examples/walking-skeleton/graph.py), [`live-claude-local-git`](https://github.com/realkarych/kora/blob/master/examples/live-claude-local-git/graph.py) |
| Candidate selection with bound VCS draft approval | No | No (authored IR check only) | [`sql_orders`](https://github.com/realkarych/kora/blob/master/examples/sql_orders/graph.py) |

### Human input versus approval and candidate selection

Inbox agents use the default `.summary` output. Git approval graphs require explicit outputs. Use `outputs=[StructuredOutput("summary")]` for a summary alone, as in `walking-skeleton`, and include `VcsRef("change")` when the agent produces a commit.

- `node.human_input("review", result=agent_var, question="...")` finishes a two-step team Inbox workflow. Use a nonblank question of up to 512 printable characters. The step fails if nobody answers within an hour. The `support_topic` graph on the recorded Codex staging service adds a `node.check` step with `rule=CheckRule.QUOTE_IN_INPUT`, `source="data.message"`, and `quote="answer.quote"`. The review receives `evidence=proof.report`. See [team deployments](./team.md).
- For Git approval, declare `repo`, `rev`, and `vcs=Vcs.GIT` on `@Graph`. The CLI examples set `harness=Harness.CLAUDE` on the agent and use `check.after(prepare)` to run the check after it. The `approval(...)` call sets `channel=ApprovalChannel.CLI` and `on_expiry=OnExpiry.FAIL`. In `live-claude-local-git`, the agent declares `outputs=[VcsRef("change")]`. The approval takes `inputs=[Input("change", prepare.change), Input("gate", check)]` and uses `binds=ApprovalBindings(vcs_ref=ApprovalTarget.CHANGE, gate_digests=["inputs.gate"])` to tie the decision to the commit and check result.
- In `examples/sql_orders/graph.py`, parallel Claude agents each declare `outputs=[VcsRef("change"), StructuredOutput("summary")]`. A command benchmarks each candidate. One selector picks the winner. The draft approval uses `channel=ApprovalChannel.VCS`, `draft=True`, and `ApprovalBindings` with `vcs_ref=ApprovalTarget.WINNER_CHANGE` for the winning change and all three checks. See [examples](./examples.md).

## Compile command and IR output

Compile any graph file to JSON IR with `--format json`. The `--format` flag is required.

```sh
kora compile graph.py --format json
```

Exit status `0` writes canonical IR JSON to stdout. Exit status `1` writes structured validation diagnostics to stderr. Exit status `2` indicates invalid CLI arguments. Running `kora deploy graph.py` or `kora run graph.py` runs the same static compiler locally before uploading JSON IR.

In a separate Python script, import `compile_graph` from `kora` and pass the graph file as a `Path`. It returns `CompiledGraph` on success or `CompileFindings` for graph errors. Both types come from `kora.graph`. If validation cannot finish, the function raises `CompileIncomplete` from `kora.errors`.

For actual Python imports, [verify the SDK in that interpreter](./integrations.md). The CLI can compile a graph without installing `kora` in your editor’s environment.

The emitted IR document uses fixed top-level paths.

- `ir_version` is `"1.0"` and `meta.source_digest` holds the SHA-256 of the raw `.py` bytes.
- `type_contracts` lists the built-in artifact contracts used by the graph (`AgentSession`, `StructuredOutput`, `CommandResult`, `VcsRef`).
- `graph.id`, `graph.namespace`, `graph.params`, and `graph.triggers` (`[{"kind": "manual"}]`) hold graph metadata.
- `graph.nodes.<node_id>` holds each node's `kind`, `source`, `inputs`, `outputs`, `config`, and optional `depends_on`, `trigger_rule`, `retry`, and `attempt_invariant`.
- `graph.subgraphs.<body_id>` holds lowered `@subgraph` definitions when present.
- `runtime` declares `{"runtime": "local", "vcs": "git"}` plus `approval_channels` for candidate-selection graphs.

Compiled IR always sets `source.file` to `"<source>"` while keeping original line numbers, so identical bytes produce the same IR digest under any filename. Local `kora compile` diagnostics show the safe `.py` basename (up to 128 ASCII letters, digits, dots, underscores, or hyphens without `..`).

## Common diagnostics

Both `kora compile` and `kora deploy` return structured codes with line numbers or IR paths.

| Code | Meaning | Typical fix |
| --- | --- | --- |
| `DSL002` | Duplicate node ID in fixed or approval forms | Give every node a unique lowercase ID |
| `DSL003` | Invalid input, port, path, retry policy, subgraph connection, cycle, or unsupported `tools=False` combination | Check `inputs=[Input("data", PARAMS)]` or `Input("draft", first.summary)`, remove cycles, and use `tools=False` only on scratch Codex or Pi (with an unprefixed `model` on Pi) |
| `DSL011` | Unsupported keyword argument on a node | Compare spelling with the diagnostic hint and remove `retry` from fixed `feedback_report` |
| `DSL016` | Unknown graph decorator keyword.  Source size, 1,024-token cap, nesting limit, syntax, import, or Pydantic error | Check imports, use `BaseModel` for compact schemas, remove escapes, or fix unsupported model types |
| `IR018` | The service cannot run this agent’s `harness` | In Personal, install the named client on `PATH` or configure its executable and restart. In Team, check the pinned client. |
| `IR022` | Invalid inline JSON Schema or unresolved `$ref` | Fix schema keywords and keep references local |
| `IR028` | Deployment profile mismatch, type incompatibility, or policy refusal | Remove tool policies on personal agents, use `tools` only with Personal Codex or Pi and reserve `tools=False` for scratch steps, restrict `feedback_report` topics, or match the service profile |
