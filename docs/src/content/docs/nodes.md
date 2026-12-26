---
title: "Nodes and built-in operations"
description: "API reference for node.agent, node.transform, node.command(op=...), and the fixed feedback_report command."
sidebar:
  label: "Nodes"
---

Personal graphs build workflows from `node.agent`, built-in `node.transform` (or `node.command(..., op=...)`), `branch`, `node.subgraph`, and the fixed `feedback_report` command. Assign every node call except `branch(...)` to a distinct local variable. See [data flow](./data-flow.md) for wiring inputs and [retries and subgraphs](./retries.md) for repetition controls.

## Agent nodes

`node.agent(node_id, ...)` runs one tool-free Codex or Pi turn and validates its JSON answer against `output_schema`.

| Keyword | Required | Default | Rules |
| --- | --- | --- | --- |
| `harness` | Yes | None | `"codex"` or `"pi"`. Every agent in the graph must match the running service harness (`IR018` otherwise). |
| `prompt` | Yes | None | Plain literal string without template markers |
| `inputs` | Yes | None | Dict of 1 to 32 named inputs (`$params`, `producer.port`, `select(...)`, or `optional(...)`) |
| `output_schema` | Yes | None | Object JSON Schema dict or `BaseModel` subclass |
| `output` | No | `{"summary": StructuredOutput}` | One custom `StructuredOutput` port name distinct from `"session"` |
| `trigger_rule` | No | `"all_success"` | `"all_success"`, `"none_failed_min_one_success"`, or `"one_success"` |
| `retry` | No | 1 attempt | Step retry policy dict (1 to 3 attempts) |
| `attempt_invariant` | No | Omitted | Only `True` inside a `@subgraph` body |

Every agent emits two ports, the native `session` (`AgentSession`) and one `StructuredOutput` port (`summary` by default). The agent receives its resolved JSON inputs under their declared keys, up to 64 KiB combined, and its total config must stay within 64 KiB.

Personal agents are strictly tool-free. Omitting `tool_policy`, `permission_mode`, `sandbox`, and `network_policy` is mandatory. Including any of those fields, even a restrictive override, fails personal deployment with `IR028`. Secrets and shell execution are unavailable.

## Built-in transforms

`node.transform(node_id, ...)` and `node.command(node_id, op=..., ...)` are interchangeable aliases that emit the exact same IR. Both launch Kora's pinned built-in operation in isolation with JSON on standard input and write canonical JSON to `report.json`.

| Keyword | Required | Default | Rules |
| --- | --- | --- | --- |
| `op` | Yes | None | `"project"`, `"merge"`, or `"compare"` |
| `inputs` | Yes | None | Dict of 1 to 32 named inputs |
| `spec` | Yes | None | Literal dict matching the chosen `op`, max 64 KiB encoded |
| `output_schema` | Yes | None | Object JSON Schema dict or `BaseModel` subclass |
| `output` | No | `{"output": StructuredOutput}` | One custom `StructuredOutput` port name distinct from `"result"` |
| `trigger_rule` | No | `"all_success"` | `"all_success"`, `"none_failed_min_one_success"`, or `"one_success"` |
| `retry` | No | 1 attempt | Step retry policy dict (1 to 3 attempts) |
| `attempt_invariant` | No | Omitted | Only `True` inside a `@subgraph` body |

Every transform emits two ports, the native `result` (`CommandResult`) and one `StructuredOutput` port (`output` by default). Input payload size is capped at 1 MiB and output size at 256 KiB. The compiler stores the declared input port order in the command payload, so execution completion order never changes port order.

### Project operation

`op="project"` builds a JSON object containing 1 to 128 output keys. Each value in `spec` uses one of three forms.

```python
audit = node.transform(
    "audit",
    op="project",
    trigger_rule="none_failed_min_one_success",
    inputs={
        "a": optional(link.output),
        "b": optional(review.output),
        "meta": "$params",
    },
    spec={
        "action": {"coalesce": ["a.action", "b.action"]},
        "source": "meta.queue",
        "version": {"literal": 1},
    },
    output_schema=AuditRecord,
)
```

- **Port path string** (`"meta.queue"` or `"a"`) reads a declared input or nested object field. Missing fields fail the step with `artifact_invalid` (`missing_field`). A present JSON `null` remains `null` if `output_schema` allows it.
- **Literal** (`{"literal": value}`) emits a constant JSON value checked at compile time against `output_schema` (including array `prefixItems` and integer versus fractional numbers).
- **Coalesce** (`{"coalesce": ["a.action", "b.action"]}`) reads from distinct declared input ports. At runtime, exactly one listed port must be present. Zero active ports or more than one active port fails the step with `artifact_invalid` (`coalesce_requires_one_input`).

### Merge operation

`op="merge"` combines array inputs. Select array fields with `select(...)` when upstream outputs are objects. All inputs are required (`optional(...)` is rejected). Empty arrays participate in the result.

| Spec key | Required | Default | Behavior |
| --- | --- | --- | --- |
| `mode` | Yes | None | `"concat"` (keep all items in port order), `"union"` (distinct items, first seen wins), or `"intersect"` (items present in every non-coverage input, first seen wins) |
| `field` | No | `"items"` | Output key holding the merged array (cannot be `"group_count"` or `"distinct_count"`) |
| `dedup_by` | No | Omitted | Dotted path to a non-empty string key on each record for deduplication |
| `coverage` | No | Omitted | Input port name holding the reference list. Excluded from the merged output and checked before deduplication for duplicate (`68`), unknown (`67`), or missing (`69`) IDs. Requires at least 2 input ports. |
| `id` | No | `"id"` | Only valid with `coverage`. Dotted path to each record's non-empty string ID (string items use themselves). |
| `group_count` | No | Omitted | Dotted path to a non-empty string field. Adds `"group_count": {key: count}` to the output object. |
| `distinct_count` | No | Omitted | Dotted path to a non-empty string field. Adds `"distinct_count": int` to the output object. |

```python
combine = node.transform(
    "combine",
    op="merge",
    inputs={
        "reference": select("$params", "messages"),
        "en": select(english.summary, "items"),
        "es": select(spanish.summary, "items"),
    },
    spec={
        "mode": "concat",
        "coverage": "reference",
        "group_count": "language",
        "distinct_count": "customer_id",
    },
    output_schema={"type": "object"},
)
```

### Compare operation

`op="compare"` requires all inputs (`optional(...)` is rejected) and supports two modes.

- **`mode="sets"`** takes exactly 2 array inputs containing unique non-empty string IDs or objects keyed by `id` (override with `"id": "path"`). It outputs sorted `both`, `left_only`, `right_only`, and `conflicts` (`[{"id": ..., "source": "<port_name>"}]`). Only the selected key is compared, so changes to non-key fields on the same ID do not appear in `conflicts`.
- **`mode="winner"`** takes at least 2 inputs, each a finite integer or float (booleans are rejected) or an object containing a numeric `score` field (override with `"score": "path"`). It outputs `{"winner": "<port_name>", "score": <number>}`. The highest score wins and ties go to the first declared port in `inputs`.

```python
delta = node.transform(
    "delta",
    op="compare",
    inputs={
        "left": select(a.summary, "ids"),
        "right": select(b.summary, "ids"),
    },
    spec={"mode": "sets"},
    output_schema=Comparison,
)
best = node.transform(
    "best",
    op="compare",
    inputs={"fast": fast_score.summary, "exact": exact_score.summary},
    spec={"mode": "winner"},
    output_schema=Winner,
)
```

## Fixed feedback report command

The pinned command `cmd=["python", "-m", "kora.standalone.feedback_report"]` supports the legacy personal report shapes in [`weekly-report`](https://github.com/realkarych/kora/blob/master/examples/weekly-report/graph.py), [`match-request`](https://github.com/realkarych/kora/blob/master/examples/match-request/graph.py), and [`compare-matches`](https://github.com/realkarych/kora/blob/master/examples/compare-matches/graph.py). A downstream typed `node.transform` can also read its `.report` output.

```python
_rank = node.command(
    "rank",
    cmd=["python", "-m", "kora.standalone.feedback_report"],
    inputs={"data": "$params", "groups": classify.summary},
    output={"report": StructuredOutput},
    output_file="report.json",
)
```

It accepts only `cmd`, `inputs`, `output={"report": StructuredOutput}`, and `output_file="report.json"`. Setting `retry` on this command fails compilation with `DSL011` and raw IR deployment with `IR028`, even for `max_attempts=1`.

Four input maps are valid, each bound to `$params` under `"data"` and complete agent `.summary` outputs.

| Input keys | Mode | Upstream schema requirement |
| --- | --- | --- |
| `data`, `groups` | Topic ranking | Agent `output_schema` requires `groups` array whose items require `topic` restricted to `"billing"` and/or `"delivery"` via `enum` or `const` (`IR028` otherwise) |
| `data`, `matches` | Single-match selection | Agent `output_schema` requires `ids` array of strings |
| `data`, `suggestions` | Review list | Agent `output_schema` requires `ids` array of strings |
| `data`, `left`, `right` | Two-agent comparison | Two independent agents (each on 1 attempt, no dependency between them) with `ids` array of strings |

Validation failures exit with fixed codes mapped to failure reasons without printing private message text.

| Exit status | Reason | Meaning |
| --- | --- | --- |
| `65` | `invalid_report_input` | Invalid JSON, shape, size, or field format |
| `66` | `invalid_topic` | Unsupported topic (events also report `invalid_topic` for duplicate topics) |
| `67` | `unknown_message_id` | Group references an ID outside the input batch |
| `68` | `duplicate_message_id` | Message ID repeated in input or assignment |
| `69` | `missing_message_id` | Input message omitted from all groups |
| `70` | `duplicate_topic` | Multiple groups share the same topic |
| `71` | `unknown_candidate_id` | Selection references an ID outside `items` |
| `72` | `duplicate_candidate_id` | Candidate ID repeated in `items` or within one answer |
