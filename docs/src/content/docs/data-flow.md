---
title: "Data flow, branches, and joins"
description: "Wire $params, select, optional, CEL branch expressions, join trigger rules, and final run result selection."
sidebar:
  label: "Data flow"
---

Personal graphs connect parameters, upstream structured outputs, CEL branches, and join steps through explicit `inputs` dictionaries. Every reference is checked statically during compilation and deployment.

## Parameters and input references

Every personal node declares a non-empty `inputs` dictionary mapping 1 to 32 `NodeId` port names to one of four binding forms.

| Form | Meaning | Rules |
| --- | --- | --- |
| `"$params"` | Whole run parameter object | Cannot be wrapped in `optional(...)` and cannot feed a `branch` directly |
| `producer.port` | Whole `StructuredOutput` from an upstream node | Defaults are `agent.summary`, `transform.output`, and `feedback_report.report`, or a custom port declared in `output=` |
| `select(ref, "a.b")` | Nested field from `"$params"` or `producer.port` | Requires importing `select` from `kora`. Segments match `[A-Za-z_][A-Za-z0-9_]*`, up to 4,096 characters. |
| `optional(ref)` or `optional(select(ref, "a"))` | Branch alternative at a join | Requires importing `optional` from `kora` and a join `trigger_rule` on the consumer |

Native ports (`session` on an agent and `result` on a transform) cannot be bound as structured inputs in personal graphs.

Path selection checks known object schemas at compile time and fails with `DSL003` when a path crosses a non-object or names a field excluded by `properties` or `additionalProperties: false`. At runtime, a missing object key fails the step with `artifact_invalid` (`missing_field`). A present JSON `null` stays `null` as a value.

## Dependencies and port types

Input bindings define execution order automatically. Forward variable references are permitted, so a `branch(...)` call can appear before the nodes it targets. Combined data edges and branch control edges must stay acyclic (`DSL003` otherwise). Explicit `>>` edges are refused in personal graphs.

On `op="project"` transforms, Kora checks type overlap between each input path (or literal) and the target field in `output_schema` at both compile and deploy time.

- Disjoint types fail compilation with `IR028`, such as projecting `Optional[str]` into `int` or projecting a fractional literal `7.5` into `int`.
- Overlapping types compile and are verified against the actual runtime value, such as `Optional[str]` into `str` or `float` into `int` (which passes on `7` and fails on `7.5`).

## Branch signatures and targets

Import `branch` from `kora` to route execution on checked data. Personal DAGs support two call signatures.

```python
branch(
    "choose",
    inputs={"candidate": search.matches},
    when="size(inputs.candidate.ids) == 1",
    then=link,
    otherwise=review,
)
```

```python
branch(
    "route",
    inputs={"result": search.summary},
    cases=[
        ("size(inputs.result.ids) == 0", empty),
        ("size(inputs.result.ids) == 1", link),
    ],
    default=review,
)
```

In ordered `cases`, the first predicate evaluating to `true` wins and `default` runs when no case matches. The fixed `match_request` example uses a separate two-call legacy form (`branch("decide", "expr", then=a, else_=b)(choice=match.summary)`) reserved for two terminal `feedback_report` commands.

Branch rules apply statically across the graph.

- All branch inputs must be required upstream `StructuredOutput` values. Both `"$params"` and `optional(...)` are refused.
- Each target can be one node variable, a list or tuple of node variables (all run together when selected), or another `branch(...)` assigned to a variable for nested branching. Inside a `@subgraph`, one route must be `"$fail_attempt"` as covered in [retries and subgraphs](./retries.md).
- Every target node can belong to only one branch target group. Sharing one node across two branches or two cases fails compilation.
- Unselected targets are skipped with zero attempts.

## CEL expressions and limits

Branch predicates run in Kora's checked CEL evaluator against `inputs.<port_name>` and must type-check to `bool`. Expressions can have at most 4,096 code points, AST depth 32, 4 comprehensions, and comprehension nesting depth 2.

| Category | Supported syntax |
| --- | --- |
| Comparisons and logic | `==`, `!=`, `<`, `<=`, `>`, `>=`, `&&`, `\|\|`, `!`, `in`, ternary `a ? b : c`, `has(inputs.x.field)` |
| Arithmetic and access | `+`, `-`, `*`, `/`, `%`, `.field`, `[index]` |
| Strings and regex | `s.contains(sub)`, `s.startsWith(pre)`, `s.endsWith(suf)`, `s.matches(re)` |
| Collections and macros | `size(x)` or `x.size()`, `all`, `exists`, `exists_one`, `map`, `filter` |
| Type conversions | `int`, `uint`, `double`, `string`, `bytes`, `duration`, `timestamp` |

Before evaluation, Kora projects the data read by the expression under strict runtime bounds. Exceeding any bound fails the branch with `cel_bound_exceeded` before selecting a target, leaving downstream targets `upstream_failed`.

| Bound | Limit | Private log reason |
| --- | --- | --- |
| Total projected values (including containers) | 256 values | `values_limit_256` |
| Compact JSON bytes | 4,096 UTF-8 bytes | `bytes_limit_4096` |
| Items in one object or list | 1,000 items | `items_limit_1000` |
| Single string length | 16,384 UTF-8 bytes | `string_bytes_limit_16384` |
| Nesting depth | 32 levels | `depth_limit_32` |

Use `select(producer.port, "ids")` on a branch input when only a small field is needed, so unrelated fields from a large payload do not count toward the 256-value or 4,096-byte projection budget.

## Joins, skip propagation, and run result

Nodes default to `trigger_rule="all_success"`. A join that merges exclusive branch paths must set `trigger_rule` to `"none_failed_min_one_success"` or `"one_success"` and wrap branch-specific inputs in `optional(...)`.

- Only unselected branch paths are omitted. Every predecessor of a join must reach a terminal state before the join runs.
- A failed or cancelled producer blocks the join even with `trigger_rule="one_success"`, marking the join `upstream_failed`.
- Skips propagate through required dependencies and through a join when every predecessor skips.
- Static route analysis rejects graphs where a node's required inputs can never succeed together on any branch route (`IR028`), where an `optional(...)` input wraps a node that always runs, or where a branch route ends with no completed data sink.

When a run succeeds, `kora result run_ID` returns the `StructuredOutput` of the completed sink node (a completed data node with no completed downstream consumer). If multiple data sinks complete on the same route, Kora returns the sink with the lexicographically first node ID.

## Complete multi-way example

This personal graph routes an agent's match count across three cases and joins the active branch into one final summary.

```python title="graph.py"
from kora import branch, graph, node, optional, select
from pydantic import BaseModel


class Matches(BaseModel):
    ids: list[str]


class Outcome(BaseModel):
    route: str


@graph(namespace="default", runtime="local")
def triage_matches():
    search = node.agent(
        "search",
        harness="codex",
        prompt="Return all matching ticket IDs.",
        inputs={"tickets": select("$params", "tickets")},
        output_schema=Matches,
    )
    empty = node.transform(
        "empty",
        op="project",
        inputs={"m": search.summary},
        spec={"route": {"literal": "new_ticket"}},
        output_schema=Outcome,
    )
    single = node.transform(
        "single",
        op="project",
        inputs={"m": search.summary},
        spec={"route": {"literal": "link"}},
        output_schema=Outcome,
    )
    many = node.transform(
        "many",
        op="project",
        inputs={"m": search.summary},
        spec={"route": {"literal": "review"}},
        output_schema=Outcome,
    )
    branch(
        "route",
        inputs={"ids": select(search.summary, "ids")},
        cases=[
            ("size(inputs.ids) == 0", empty),
            ("size(inputs.ids) == 1", single),
        ],
        default=many,
    )
    final = node.transform(
        "final",
        op="project",
        trigger_rule="none_failed_min_one_success",
        inputs={
            "a": optional(empty.output),
            "b": optional(single.output),
            "c": optional(many.output),
        },
        spec={"route": {"coalesce": ["a.route", "b.route", "c.route"]}},
        output_schema=Outcome,
    )
```

## Common data-flow errors

| Stage and code | Cause | Fix |
| --- | --- | --- |
| Compile `DSL003` | Unknown producer, wrong port (such as `.session`), bad dotted path, `optional("$params")`, or cycle | Check variable and port names, use `StructuredOutput` ports, and break the cycle |
| Compile `IR028` | `optional(...)` without join `trigger_rule`, impossible mandatory inputs across branches, or empty route | Add `trigger_rule="none_failed_min_one_success"` or align branch targets and dependencies |
| Runtime `artifact_invalid` | `missing_field` on `select`/path or `coalesce_requires_one_input` on a join | Verify the upstream JSON keys and confirm only one coalesced branch runs |
| Runtime `cel_bound_exceeded` | Projected branch input exceeded 256 values or 4,096 bytes | Narrow the branch input with `select(...)` or shorten the projected list |

For inspecting private failure reasons in `service.log`, see [troubleshooting](./troubleshoot.md).
