---
title: "Data flow, branches, and joins"
description: "Pass parameters and step results with Input, select fields, route work with branches, and join the results."
sidebar:
  label: "Data flow"
---

Use `Input(name, source)` to tell a step what to read. For example, `inputs=[Input("draft", first.summary)]` gives the step the `summary` output of `first` under the name `draft`. Kora checks the references when you compile and deploy.

## Parameters and input references

List 1 to 32 `Input` objects in `inputs` in the order the step should read them. Give each a distinct name that follows the [node ID rules](./dsl.md) and choose one of these sources.

| Form | Meaning | Rules |
| --- | --- | --- |
| `PARAMS` | All run parameters | Import `PARAMS` from `kora.graph`. You cannot wrap it in `optional(...)` or pass it directly to a `branch`. |
| `producer.port` | Whole `StructuredOutput` from an upstream node | Use `agent.summary`, `transform.output`, `feedback_report.report`, or `search.port` for a custom name such as `outputs=[StructuredOutput("matches")]` |
| `select(ref, "a.b")` | Nested field from `PARAMS` or `producer.port` | Import `select` from `kora.graph`. Path segments match `[A-Za-z_][A-Za-z0-9_]*`, up to 4,096 characters. |
| `optional(ref)` or `optional(select(ref, "a"))` | Branch alternative at a join | Import `optional` from `kora.graph` and set a join `trigger_rule` on the consumer |

Native ports (`session` on an agent and `result` on a transform) cannot be bound as structured inputs in personal graphs.

Path selection checks known object schemas at compile time and fails with `DSL003` when a path crosses a non-object or names a field excluded by `properties` or `additionalProperties: false`. At runtime, a missing object key fails the step with `artifact_invalid` (`missing_field`). A present JSON `null` stays `null` as a value.

## Dependencies and port types

Inputs and branches determine execution order. Kora allows forward references, but declaring targets before `branch(...)` lets your editor resolve their names. Together these dependencies must contain no cycles (`DSL003`). Personal graphs reject explicit ordering between steps. Only the Git CLI approval workflow uses `check.after(prepare)`.

For `Project`, Kora checks at compile and deploy time whether each source field or constant and its destination in `output_schema` allow any values in common.

- Disjoint types fail compilation with `IR028`, such as projecting `Optional[str]` into `int` or projecting a fractional literal `7.5` into `int`.
- Overlapping types compile and are verified against the actual runtime value, such as `Optional[str]` into `str` or `float` into `int` (which passes on `7` and fails on `7.5`).

## Branch signatures and targets

Import `branch` from `kora.graph`. Use `when` for two paths. To check several conditions in order, also import `Case` and pass a list of cases.

```python
branch(
    "choose",
    inputs=[Input("candidate", search.port)],
    when="size(inputs.candidate.ids) == 1",
    then=link,
    otherwise=review,
)
```

```python
branch(
    "route",
    inputs=[Input("result", search.summary)],
    cases=[
        Case(when="size(inputs.result.ids) == 0", then=empty),
        Case(when="size(inputs.result.ids) == 1", then=link),
    ],
    default=review,
)
```

Kora selects the first true condition in `cases` and uses `default` if none match. In the `match_request` example, `inputs=[Input("choice", match.summary)]` supplies the agent’s answer. The condition `when="size(inputs.choice.ids) == 1"` selects `then=link` or `otherwise=review` between two final `feedback_report` commands.

Branch rules apply statically across the graph.

- All branch inputs must be required upstream `StructuredOutput` values. Both `PARAMS` and `optional(...)` are refused.
- Each target can be one node variable, a list or tuple of node variables (all run together when selected), or another `branch(...)` assigned to a variable for nested branching. Inside a `@subgraph`, one route must be `FAIL_ATTEMPT` as covered in [retries and subgraphs](./retries.md).
- Every target node can belong to only one branch target group. Sharing one node across two branches or two cases fails compilation.
- Unselected targets are skipped with zero attempts.

## CEL expressions and limits

Branch predicates run in Kora's checked CEL evaluator against `inputs.<port_name>` and must type-check to `bool`. Expressions can have at most 4,096 code points, AST depth 32, 4 comprehensions, and comprehension nesting depth 2.

| Category | Supported syntax |
| --- | --- |
| Comparisons and logic | `==`, `!=`, `<`, `<=`, `>`, `>=`, `&&`, `\|\|`, `!`, `in`, ternary `a ? b : c`, `has(inputs.x.field)` |
| Arithmetic and access | `+`, `-`, `*`, `/`, `%`, `.field`, `[index]` |
| Strings and regex | `s.contains(sub)`, `s.startsWith(pre)`, `s.endsWith(suf)`, `s.matches(re)` |
| Collections and macros | `size(x)` or `x.size()` on collections (`str` gives `IR011`), `all`, `exists`, `exists_one`, `map`, `filter` |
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

The default is `trigger_rule=TriggerRule.ALL_SUCCESS`. To join paths where only one can run, import `TriggerRule` from `kora.policy`. Set `trigger_rule` to `TriggerRule.NONE_FAILED_MIN_ONE_SUCCESS` or `TriggerRule.ONE_SUCCESS` and wrap each branch-specific input in `optional(...)`.

- Only unselected branch paths are omitted. Every predecessor of a join must reach a terminal state before the join runs.
- A failed or cancelled producer blocks the join even with `trigger_rule=TriggerRule.ONE_SUCCESS`, marking the join `upstream_failed`.
- Skips propagate through required dependencies and through a join when every predecessor skips.
- Static route analysis rejects graphs where a node's required inputs can never succeed together on any branch route (`IR028`), where an `optional(...)` input wraps a node that always runs, or where a branch route ends with no completed data sink.

When a run succeeds, `kora result run_ID` returns the `StructuredOutput` of the completed sink node (a completed data node with no completed downstream consumer). If multiple data sinks complete on the same route, Kora returns the sink with the lexicographically first node ID.

## Complete multi-way example

This personal graph routes an agent's match count across three cases and joins the active branch into one final summary.

```python title="graph.py"
from pydantic import BaseModel

from kora import Graph
from kora.graph import (
    PARAMS,
    Case,
    Coalesce,
    Constant,
    Input,
    Project,
    Runtime,
    branch,
    node,
    optional,
    select,
)
from kora.harness import Harness
from kora.policy import TriggerRule


class Matches(BaseModel):
    ids: list[str]


class Outcome(BaseModel):
    route: str


@Graph(namespace="default", runtime=Runtime.LOCAL)
def triage_matches() -> None:
    search = node.agent(
        "search",
        harness=Harness.CODEX,
        prompt="Return all matching ticket IDs.",
        inputs=[Input("tickets", select(PARAMS, "tickets"))],
        output_schema=Matches,
    )
    empty = node.transform(
        "empty",
        op=Project([Constant("route", "new_ticket")]),
        inputs=[Input("m", search.summary)],
        output_schema=Outcome,
    )
    single = node.transform(
        "single",
        op=Project([Constant("route", "link")]),
        inputs=[Input("m", search.summary)],
        output_schema=Outcome,
    )
    many = node.transform(
        "many",
        op=Project([Constant("route", "review")]),
        inputs=[Input("m", search.summary)],
        output_schema=Outcome,
    )
    branch(
        "route",
        inputs=[Input("ids", select(search.summary, "ids"))],
        cases=[
            Case(when="size(inputs.ids) == 0", then=empty),
            Case(when="size(inputs.ids) == 1", then=single),
        ],
        default=many,
    )
    _final = node.transform(
        "final",
        op=Project([Coalesce("route", ["a.route", "b.route", "c.route"])]),
        trigger_rule=TriggerRule.NONE_FAILED_MIN_ONE_SUCCESS,
        inputs=[
            Input("a", optional(empty.output)),
            Input("b", optional(single.output)),
            Input("c", optional(many.output)),
        ],
        output_schema=Outcome,
    )
```

## Common data-flow errors

| Stage and code | Cause | Fix |
| --- | --- | --- |
| Compile `DSL003` | Unknown producer, wrong port (such as `.session`), bad dotted path, `optional(PARAMS)`, or cycle | Check variable and port names, use `StructuredOutput` ports, and break the cycle |
| Compile `IR028` | `optional(...)` without join `trigger_rule`, impossible mandatory inputs across branches, or empty route | Add `trigger_rule=TriggerRule.NONE_FAILED_MIN_ONE_SUCCESS` or align branch targets and dependencies |
| Runtime `artifact_invalid` | `missing_field` on `select`/path or `coalesce_requires_one_input` on a join | Verify the upstream JSON keys and confirm only one coalesced branch runs |
| Runtime `cel_bound_exceeded` | Projected branch input exceeded 256 values or 4,096 bytes | Narrow the branch input with `select(...)` or shorten the projected list |

For inspecting private failure reasons in `service.log`, see [troubleshooting](./troubleshoot.md).
