---
title: "Nodes and built-in operations"
description: "Configure agent inputs and outputs, build records with Project, merge lists, compare results, and run feedback_report."
sidebar:
  label: "Nodes"
---

A personal graph can use `node.agent`, `node.transform`, `node.command`, `node.step`, `node.wait`, `node.evaluate`, `node.publish`, `branch`, and `node.subgraph`. Assign each call except `branch(...)` to a distinct local variable. The examples below go inside your graph function. Check the [allowed imports](./dsl.md#allowed-imports) for the names each example uses. See [data flow](./data-flow.md) for connecting steps and [retries and subgraphs](./retries.md) for repeating them.

## Personal extensions

Use the [four extension node types](./extensions.md) at the top level of a graph. Each call takes a node ID, `inputs` and `output_schema`. Connect them via `.output`.

| Node | Additional arguments |
| --- | --- |
| `node.step` | `sha256`, `effect`, optional `secrets` and `retry`. Retries are forbidden for `non_idempotent_write` |
| `node.wait` | `event` and `timeout_seconds` from 1 to 31,536,000 |
| `node.evaluate` | `sha256`. The output includes `outcome` |
| `node.publish` | `destination` in `provider:alias` format. Publication is simulated locally |

## Agent nodes

`node.agent(node_id, ...)` runs Claude Code, Codex or Pi in personal mode and validates the final JSON answer against `output_schema`. By default, personal agents can use tools, a shell and the web even in an empty scratch directory. On scratch Personal Codex and Pi steps, you can turn tools off with `tools=False`. Team installations support Codex and Pi with tools disabled.

| Keyword | Required | Default | Rules |
| --- | --- | --- | --- |
| `harness` | Yes | None | `Harness.CLAUDE`, `Harness.CODEX`, `Harness.PI`, or `Claude(...)`, `Codex(...)`, `Pi(...)` on Personal. Personal can mix available clients. Team requires the pinned client and rejects harness overrides. |
| `repo`, `rev` | No | Scratch directory | Supply a [registered project](./coding.md) and full commit ID together |
| `images` | No | `[]` | Up to four PNG, JPEG or WebP paths in that commit |
| `skills` | No | `[]` | Up to 16 `SKILL.md` paths in that commit |
| `mcp` | No | `False` | Native servers also require permission in the [project registration](./coding.md). Claude Code reads `~/.claude/mcp.json`. |
| `prompt` | Yes | None | Plain literal string without template markers |
| `inputs` | Yes | None | List of 1 to 32 `Input(name, source)` objects. Use `PARAMS`, `producer.port`, `select(...)`, or `optional(...)` as the source. |
| `output_schema` | Yes | None | `BaseModel` subclass or `Schema` describing a JSON object |
| `outputs` | No | `[StructuredOutput("summary")]` | One `StructuredOutput` with any valid port name except `"session"` |
| `trigger_rule` | No | `TriggerRule.ALL_SUCCESS` | When only one branch can run, use a [join rule](./data-flow.md#joins-skip-propagation-and-run-result) with `optional(...)` on branch-specific inputs. |
| `retry` | No | 1 attempt | `Retry(max_attempts=2)` allows two attempts in total. The limit is three. |
| `attempt_invariant` | No | Omitted | Only `True` inside a `@subgraph` body |

For a custom output such as `outputs=[StructuredOutput("matches")]`, use `search.port`. Kora records the name `matches` in the graph. For the default output, use `search.summary`.

Every agent emits two ports, the native `session` (`AgentSession`) and one `StructuredOutput` port (`summary` by default). The agent receives its resolved JSON inputs under their declared keys, up to 64 KiB combined, and its total config must stay within 64 KiB.

Personal graphs omit `tool_policy`, `permission_mode`, `sandbox` and `network_policy`. Invalid IR structure, such as a list for `tool_policy`, can produce `API003` before the installation rejects a well-formed override with `IR028`. Agents run as the local user. Kora does not inject graph secrets.

Import `Codex`, `Claude` or `Pi` from `kora.harness` and pass an empty constructor such as `harness=Pi()` inside `node.agent(...)` for the client defaults. Constructors accept keyword arguments only, including optional `model`, `effort` (`low`, `medium`, `high` or `xhigh`) and `temperature` (from 0 to 2). `Codex(...)` also accepts `disabled_features` as a literal list of feature names. The selected provider must support the settings. A subscription can report all tokens without a dollar estimate.

### Run a step without tools

Use `tools=False` when the model should work only from the text, images or sampled video frames you supply. The model still receives those inputs. Omitting `tools` or setting `tools=True` keeps the usual Personal tools available. Only Personal Codex and Pi accept this option.

Choose a scratch directory. Leave out Git references, `workspace`, skills, MCP servers and native video. For a video, use `media_mode=MediaMode.FRAMES`. Each successful step must finish in one turn.

- **Codex** starts an isolated, read-only thread. Kora checks the thread settings before sending the prompt. The model has no shell, network, web search or `view_image` tool. Project instructions, skills, apps and plugins are off. You can disable more features with `disabled_features`.
- **Pi** needs an explicit model name without a provider prefix. Kora selects `openai-codex/<model>`, passes `--no-tools` and `--no-context-files`, and skips your Pi settings file. Pi cannot confirm the tool list before receiving the prompt. Use a trusted installation. Kora checks the reported provider, API and model and rejects a turn that declares or calls a tool.

In this example Codex summarizes the input and Pi edits the summary.

```python
from pydantic import BaseModel

from kora.graph import PARAMS, Input, Runtime, graph, node
from kora.harness import GPT_5_4, Codex, Pi


class Draft(BaseModel):
    text: str


class Review(BaseModel):
    summary: str


@graph(namespace="default", runtime=Runtime.LOCAL, params=Draft)
def scratch_review() -> None:
    read = node.agent(
        "read",
        harness=Codex(tools=False),
        prompt="Summarize the supplied text without using tools.",
        inputs=[Input("data", PARAMS)],
        output_schema=Review,
    )
    _curate = node.agent(
        "curate",
        harness=Pi(model=GPT_5_4, tools=False),
        prompt="Refine the summary into one clear sentence.",
        inputs=[Input("draft", read.summary)],
        output_schema=Review,
    )
```

## Built-in transforms

Use `node.transform(node_id, op=..., ...)` or `node.command(node_id, op=..., ...)`. Both compile to the same instructions. Kora runs the built-in operation in isolation, passes JSON on standard input, and writes canonical JSON to `report.json`.

| Keyword | Required | Default | Rules |
| --- | --- | --- | --- |
| `op` | Yes | None | One `Project`, `Merge`, `CompareSets`, or `PickWinner`. Settings must fit in 64 KiB of canonical JSON. |
| `inputs` | Yes | None | Ordered list of 1 to 32 `Input(name, source)` objects |
| `output_schema` | Yes | None | `BaseModel` subclass or `Schema` describing a JSON object |
| `outputs` | No | `[StructuredOutput("output")]` | One `StructuredOutput` with any valid port name except `"result"` |
| `trigger_rule` | No | `TriggerRule.ALL_SUCCESS` | When only one branch can run, use a [join rule](./data-flow.md#joins-skip-propagation-and-run-result) with `optional(...)` on branch-specific inputs. |
| `retry` | No | 1 attempt | `Retry(max_attempts=2)` allows two attempts in total. The limit is three. |
| `attempt_invariant` | No | Omitted | Only `True` inside a `@subgraph` body |

Every transform emits two ports, the native `result` (`CommandResult`) and one `StructuredOutput` port (`output` by default). Input payload size is capped at 1 MiB and output size at 256 KiB. The compiler stores the declared input port order in the command payload, so execution completion order never changes port order.

### Project operation

Save this complete graph as `echo.py`. Compilation works offline. With Personal running, the second command copies `hello` into `output.text` without a model call.

```python
from pydantic import BaseModel

from kora.graph import PARAMS, Copy, Input, Project, Runtime, graph, node


class Message(BaseModel):
    text: str


@graph(namespace="default", runtime=Runtime.LOCAL, params=Message)
def echo_message() -> None:
    _echo = node.transform(
        "echo",
        op=Project([Copy("text", "data.text")]),
        inputs=[Input("data", PARAMS)],
        output_schema=Message,
    )
```

```sh
kora compile echo.py --format json
kora run echo.py --param 'text="hello"' --json
```

`Project` builds a JSON object. List 1 to 128 fields, giving the output name first in each `Copy`, `Constant`, or `Coalesce`.

```python
audit = node.transform(
    "audit",
    op=Project(
        [
            Coalesce("action", ["a.action", "b.action"]),
            Copy("source", "meta.queue"),
            Constant("version", 1),
        ]
    ),
    trigger_rule=TriggerRule.NONE_FAILED_MIN_ONE_SUCCESS,
    inputs=[
        Input("a", optional(link.output)),
        Input("b", optional(review.output)),
        Input("meta", PARAMS),
    ],
    output_schema=AuditRecord,
)
```

- `Copy(name, path)` reads a whole input (`"a"`) or a nested field (`"meta.queue"`). A missing field fails the step with `artifact_invalid` (`missing_field`). An explicit JSON `null` stays `null` if `output_schema` allows it.
- `Constant(name, value)` writes a fixed JSON value, including a list or nested object. Kora checks it against `output_schema` at compile time, including array `prefixItems` and the distinction between whole and fractional numbers.
- `Coalesce(name, paths)` reads from exactly one of several distinct input ports. If none or several are present, the step fails with `artifact_invalid` (`coalesce_requires_one_input`).

### Merge operation

`Merge` combines arrays. Use `select(...)` to read an array from an object. All inputs are required (`optional(...)` is rejected). Empty arrays participate in the result.

With `dedup_by`, even `MergeMode.CONCAT` keeps only the first row for each key in input order. Both `group_count` and `distinct_count` use the rows in the final merged array.

| `Merge` keyword | Required | Default | Behavior |
| --- | --- | --- | --- |
| `mode` | Yes | None | `MergeMode.CONCAT` (append arrays in input order), `MergeMode.UNION` (distinct items, first seen wins), or `MergeMode.INTERSECT` (items present in every non-coverage input, first seen wins) |
| `field` | No | `"items"` | Output key holding the merged array (cannot be `"group_count"` or `"distinct_count"`) |
| `dedup_by` | No | Omitted | Dotted path to a non-empty string key on each record for deduplication |
| `coverage` | No | Omitted | Input port name holding the reference list. Excluded from the merged output and checked before deduplication for duplicate (`68`), unknown (`67`), or missing (`69`) IDs. Requires at least 2 input ports. |
| `id` | No | `"id"` | Only valid with `coverage`. Dotted path to each record's non-empty string ID (string items use themselves). |
| `group_count` | No | Omitted | Dotted path to a non-empty string field. Adds `"group_count": {key: count}` to the output object. |
| `distinct_count` | No | Omitted | Dotted path to a non-empty string field. Adds `"distinct_count": int` to the output object. |

```python
combine = node.transform(
    "combine",
    op=Merge(
        mode=MergeMode.CONCAT,
        coverage="reference",
        group_count="language",
        distinct_count="customer_id",
    ),
    inputs=[
        Input("reference", select(PARAMS, "messages")),
        Input("en", select(english.summary, "items")),
        Input("es", select(spanish.summary, "items")),
    ],
    output_schema=Schema(type=JsonType.OBJECT),
)
```

### Compare operation

Use `CompareSets` to find differences or `PickWinner` to choose the highest score. Both require all inputs and reject `optional(...)`.

- `CompareSets()` takes two arrays of unique non-empty string IDs or objects with an `id` field. Use `CompareSets(id="path")` to choose a different field. The result contains sorted `both`, `left_only`, `right_only`, and `conflicts` (`[{"id": ..., "source": "<port_name>"}]`). Only the chosen field is compared. Other differences for the same ID do not appear in `conflicts`.
- `PickWinner()` takes at least two inputs. Each is a finite integer or float (booleans are rejected) or an object with a numeric `score`. Use `PickWinner(score="path")` to choose another field. The result is `{"winner": "<port_name>", "score": <number>}`. The highest score wins. Ties go to the first port in `inputs`.

```python
delta = node.transform(
    "delta",
    op=CompareSets(),
    inputs=[
        Input("left", select(a.summary, "ids")),
        Input("right", select(b.summary, "ids")),
    ],
    output_schema=Comparison,
)
best = node.transform(
    "best",
    op=PickWinner(),
    inputs=[Input("fast", fast_score.summary), Input("exact", exact_score.summary)],
    output_schema=Winner,
)
```

## <span id="fixed-feedback-report-command"></span>Built-in feedback_report command

Pass `cmd=["python", "-m", "kora.standalone.feedback_report"]` to `node.command` to generate this built-in report. See [`weekly-report`](https://github.com/realkarych/kora/blob/master/examples/weekly-report/graph.py), [`match-request`](https://github.com/realkarych/kora/blob/master/examples/match-request/graph.py), and [`compare-matches`](https://github.com/realkarych/kora/blob/master/examples/compare-matches/graph.py). A later `node.transform` can read its `.report` output.

```python
_rank = node.command(
    "rank",
    cmd=["python", "-m", "kora.standalone.feedback_report"],
    inputs=[Input("data", PARAMS), Input("groups", classify.summary)],
    outputs=[StructuredOutput("report")],
    output_file="report.json",
)
```

It accepts only `cmd`, `inputs`, `outputs=[StructuredOutput("report")]`, and `output_file="report.json"`. Setting `retry` on this command fails compilation with `DSL011` and raw IR deployment with `IR028`, even for `Retry(max_attempts=1)`.

Personal and local Team graphs reject arbitrary executables in `cmd`. For a custom check in Personal, use [a pinned Python function](./extensions.md) with `node.step`. On Team, run such a check separately.

Use one of four sets of input names. Each includes `Input("data", PARAMS)` and complete `.summary` outputs from agents.

| Input names | Mode | Upstream schema requirement |
| --- | --- | --- |
| `data`, `groups` | Topic ranking | Agent `output_schema` requires a `groups` array. Each item must require a `topic` with an `enum` or `const` constraint. |
| `data`, `matches` | Single-match selection | Agent `output_schema` requires `ids` array of strings |
| `data`, `suggestions` | Review list | Agent `output_schema` requires `ids` array of strings |
| `data`, `left`, `right` | Two-agent comparison | Two independent agents (each on 1 attempt, no dependency between them) with `ids` array of strings |

In Kora 0.1.3, use only `billing` and `delivery` for grouping. On `master`, the [weekly report](./examples.md#weekly-report-with-customer-deduplication) can use up to 128 topic IDs declared in the pinned schema. Console shows up to 100 topics in a table. Open **Output JSON** for larger reports.

When upgrading Team from 0.1.3, update the server first, then all local workers. Only then add new topics to the schema. If the schema declares `damage`, the server rejects an older worker’s request with HTTP 409 before the report starts, even when the batch contains only `billing`. The worker may exit. Update it and check the original run before retrying.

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
