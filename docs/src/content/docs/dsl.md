---
title: "Python DSL reference"
description: "Static Python graph grammar, imports, profiles, limits, compilation output, and diagnostics."
sidebar:
  label: "Python DSL"
---

Kora compiles a restricted static subset of Python into JSON intermediate representation (IR) without importing or executing author code. The control plane validates the resulting JSON IR and never runs submitted Python.

Use this page as the language overview and index to the detailed references.

- [Schemas and Pydantic models](./schemas.md) for `params`, `output_schema`, and `BaseModel` lowering
- [Nodes and built-in operations](./nodes.md) for `node.agent`, `node.transform`, `node.command`, and `feedback_report`
- [Data flow, branches, and joins](./data-flow.md) for `$params`, `select`, `optional`, CEL predicates, and result selection
- [Retries and bounded subgraphs](./retries.md) for step `retry` policies and `@subgraph` loops

## File structure and static limits

A graph source file must be a regular `.py` file encoded in UTF-8 with no BOM, no NUL bytes, and no `# coding:` header.

| Limit | Value | Notes |
| --- | --- | --- |
| Source size | 64 KiB (65,536 bytes) | Checked before parsing |
| Python tokens | 1,024 tokens | Names, literals, punctuation, indents, and logical newlines, excluding comments and blank lines |
| Delimiter nesting | 16 levels | Combined depth of `()`, `[]`, and `{}` |
| Personal DAG nodes | 32 nodes | Includes wrapper plus every subgraph body node times `max_attempts` |
| Node input ports | 1 to 32 ports | Required per node in personal graphs |
| Agent config or transform spec | 64 KiB | Canonical JSON byte size |

Statements must appear in strict top-to-bottom order.

1. Unaliased `from ... import ...` lines.
2. Optional `BaseModel` class declarations, and optional `@subgraph` functions when `subgraph` is imported.
3. One synchronous, parameterless function decorated with `@graph(...)`, with no return annotation or `-> None`.

The parser rejects Python control flow (`if`, `for`, `while`, `try`), arbitrary function calls, prefixed strings (`f"..."`, `r"..."`, `b"..."`), and backslash escapes inside string literals. Template markers such as `{{` and `}}` are rejected in literals. Use plain single-quoted, double-quoted, or triple-quoted strings.

## Allowed imports

Every import must be an absolute `from ... import ...` statement without `as` aliases or duplicate names.

| Module | Allowed symbols | When required |
| --- | --- | --- |
| `kora` | `graph`, `node`, `select`, `optional`, `branch`, `subgraph` | Personal and team graphs (`graph` and `node` always required) |
| `kora` | `approval`, `graph`, `node` | CLI approval and candidate-selection forms |
| `kora.artifacts` | `StructuredOutput`, `VcsRef` | Required whenever referenced (`StructuredOutput` may be omitted in personal DAGs that use default output ports) |
| `pydantic` | `BaseModel`, `Field`, `ConfigDict` | Optional, import only what models use |
| `typing` | `Literal`, `Optional` | Optional, import only what models use |

## Graph decorator and identifiers

The `@graph(...)` decorator requires explicit keyword arguments.

| Profile or form | Required keywords | Optional keywords |
| --- | --- | --- |
| Personal and team text-only graphs | `namespace`, `runtime="local"` | `params` |
| CLI approval (`walking-skeleton`, local Git) | `namespace`, `repo`, `rev`, `runtime="local"`, `vcs="git"` | None |
| Candidate selection (`sql_orders`) | `namespace`, `repo`, `rev`, `runtime="local"`, `vcs="git"` | `params` |

Graph function names, `namespace`, node IDs, port names, and `@subgraph` names follow the `NodeId` grammar `^[a-z][a-z0-9_]{0,63}$`. Node IDs and local variable bindings must be distinct within each scope. Reserved names (`approval`, `graph`, `node`, `__debug__`, imported symbols, and declared model or subgraph names) cannot be reused as variable, model, or graph names.

## Supported forms by deployment profile

The compiler accepts several fixed shapes beyond general personal DAGs. Each deployment target admits only the forms its runtime implements.

| Graph shape | Reference example | Compiler | Personal macOS | Team service |
| --- | --- | --- | --- | --- |
| Single tool-free Codex or Pi agent | [`feedback`](https://github.com/realkarych/kora/blob/master/examples/feedback/graph.py), [`support-topic`](https://github.com/realkarych/kora/blob/master/examples/support-topic/graph.py) | Supported | Admitted | Admitted |
| General DAG (`agent`, `transform`, `branch`, `retry`, `@subgraph`) | [Multi-step tutorial](./graphs.md) | Supported | Admitted | Refused |
| Fixed `feedback_report` forms (rank, branch, two-agent compare) | [`weekly-report`](https://github.com/realkarych/kora/blob/master/examples/weekly-report/graph.py), [`match-request`](https://github.com/realkarych/kora/blob/master/examples/match-request/graph.py), [`compare-matches`](https://github.com/realkarych/kora/blob/master/examples/compare-matches/graph.py) | Supported | Admitted | Refused |
| Two-agent sequential chain | [`ci-triage`](https://github.com/realkarych/kora/blob/master/examples/ci-triage/graph.py) | Supported | Admitted | Refused |
| Two-step Inbox review (`node.human_input`) | [`review`](https://github.com/realkarych/kora/blob/master/examples/review/graph.py) | Supported | Refused | Admitted |
| Checked quote review (`node.check` + `node.human_input`) | [`checked-review`](https://github.com/realkarych/kora/blob/master/examples/checked-review/graph.py) | Supported | Refused | Recorded Codex staging only |
| CLI approval chain (`approval(channel="cli")` + `>>`) | [`walking-skeleton`](https://github.com/realkarych/kora/blob/master/examples/walking-skeleton/graph.py), [`live-claude-local-git`](https://github.com/realkarych/kora/blob/master/examples/live-claude-local-git/graph.py) | Supported | Refused | Refused on stock `serve-team` |
| Candidate selection with bound VCS draft approval | [`sql_orders`](https://github.com/realkarych/kora/blob/master/examples/sql_orders/graph.py) | Supported | Refused | Refused (authored IR check only) |

### Human input versus approval and candidate selection

Two separate constructs handle human review depending on the profile.

- `node.human_input("review", result=agent_var, question="...")` closes a two-step team Inbox workflow with a nonblank printable question up to 512 characters, a one-hour Inbox timeout, and failure on expiry. Adding `node.check("quote_source", rule="quote_in_input.v1", ...)` and `evidence=proof.report` targets the fixed `support_topic` recorded-Codex staging graph. See [team deployments](./team.md).
- `approval(...)` requires importing `approval` from `kora` and declaring `repo`, `rev`, and `vcs="git"` on `@graph`. In the walking-skeleton and single-agent `VcsRef` forms it uses `channel="cli"`, `on_expiry="fail"`, and an explicit `>>` edge between the Claude agent and gate command. In the candidate-selection form (`examples/sql_orders/graph.py`) it takes parallel Claude `VcsRef` candidates, per-candidate benchmark commands, one selector command, and `approval(..., channel="vcs", draft=True, binds=...)`. See [examples](./examples.md).

## Compile command and IR output

Compile any graph file to JSON IR with `--format json`. The `--format` flag is required.

```sh
kora compile graph.py --format json
```

Exit status `0` writes canonical IR JSON to stdout. Exit status `1` writes structured validation diagnostics to stderr. Exit status `2` indicates invalid CLI arguments. Running `kora deploy graph.py` or `kora run graph.py` runs the same static compiler locally before uploading JSON IR.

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
| `DSL003` | Invalid input binding, port, path, retry policy, subgraph wiring, or cycle | Bind `inputs={"data": "$params"}` or a valid `producer.port` and check for cycles |
| `DSL011` | Unsupported keyword argument on a node or decorator | Compare spelling with the diagnostic hint and remove `retry` from fixed `feedback_report` |
| `DSL016` | Source size, 1,024-token cap, nesting limit, syntax, import, or Pydantic error | Replace verbose dict schemas with `BaseModel`, remove escapes, or fix unsupported model types |
| `IR018` | Agent `harness` does not match the target service | Set every agent's `harness` to `"codex"` or `"pi"` to match the running service |
| `IR022` | Invalid inline JSON Schema or unresolved `$ref` | Fix schema keywords and keep references local |
| `IR028` | Deployment profile mismatch, type incompatibility, or policy refusal | Remove tool policies on personal agents, restrict `feedback_report` topics, or match the service profile |
