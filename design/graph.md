# Graph definitions

## Author, compile, release

Version the graph, test cases and checks together in Git. Supply task data at run time. A release identifies the exact compiled definition used by each run. Changing the default release affects subsequent starts. Already accepted runs retain their release.

ADR-0006 separates graph authoring from execution. The [example](../examples/walking-skeleton/graph.py) declares an agent, a command and an approval. The `>>` operator expresses dependency order. Use the [compiler command](#try-the-compiler) to inspect the JSON result. The example checks wiring only. Its command prints a value and proves nothing about the agent's summary.

**Every Python graph has a 1,024-token preflight limit**, including [candidate-selection graphs](#check-candidate-measurements). Source files can contain at most 64 KiB and nest delimiters up to 16 levels deep. The compiler counts Python tokens across the whole file, including names, punctuation, literals, indentation changes and logical line endings. Comments and blank lines do not count. If you see `DSL016` for exceeding the limit, [shorten verbose schemas](#keep-schemas-compact) while keeping input validation.

A `DSL016` size diagnostic gives the measured byte or token count and the limit. If you already use `BaseModel`, trim unused fields and move long descriptions out of the schema. Assign even a single `node.agent(...)` call to a local variable. For `DSL003` on a parameter binding, use a named port such as `inputs={"tickets": "$params"}` or select a field as shown in [personal graphs](#compose-personal-graphs). For `DSL011`, compare your keyword spelling with the supported names in the diagnostic hint.

### Rehearse a review offline

After [installing Kora from a trusted checkout](../README.md#install-from-a-trusted-checkout), run this from the repository root. Use your installation path if you chose a different one.

```sh
"$HOME/.local/share/kora/app/bin/python" -I -B examples/checked-review/rehearse.py
```

The [exercise](../examples/checked-review/rehearse.py) compiles both graphs locally. It uses synthetic recordings and needs no service, database, sign-in or network connection. It starts no runs, spends no model credits and saves no decisions.

1. Read each support message. Kora checks the quote against `message`. Type `accept` or `reject` to judge the proposed topic before seeing the expected `topic`. The word “paid” appears in a delivery complaint. Does it justify “billing”? An invented quote stops the review before the question.
2. Try the [CI decision template](../examples/ci-decision/graph.py). Choose `1`, `2` or `3` for each log. Then compare the recorded answers A and B. The first change fixes a wrong action. The second introduces a plausible but invented quote. Both versions miss the third original case, `package`.

Type `q` to quit. Only the team's recorded Codex test setup can run the [checked review graph](../examples/checked-review/graph.py) and request an Inbox decision.

#### Turn a miss into a regression case

In your local [cases.json](../examples/ci-decision/cases.json), keep the first three examples in order and append a copy of one of them. Invent a short job and log that preserve the clue you missed. Keep real logs, names, identifiers and secrets out of every field. Set `expected.next_action` from the decision rule and pick one example quote from the log before writing either answer. Write the mistake as A and a proposed correction as B for those same `params`. Repeat the command above.

Before the first question, the exercise validates each case's input, reference and both answers against the compiled schemas. Cases with the same `job` and `log` must agree on `expected.next_action`. Their reference quotes can differ.

Each recording passes if `next_action` matches the reference in type and value and the nonblank quote occurs literally in `log`. You judge whether the quote supports the action. [`kora eval compare`](evals.md#compare-saved-runs) checks saved runs against the entire expected JSON, including any quote. The exercise grants no approval and changes no release.

### Try the compiler

From the repository root on macOS or Linux with `uv` installed, compile [examples/walking-skeleton/graph.py](../examples/walking-skeleton/graph.py) (`--no-install-project` skips the native SQLite build):

```sh
uv sync --locked --no-dev --no-install-project --inexact
PYTHONPATH=src uv run --no-sync python -m kora compile \
  examples/walking-skeleton/graph.py --format json
```

Expect JSON with three nodes named `agent`, `gate` and `approve`. Compilation parses the file statically and does not run an agent.

Compiled graph and node locations use `<source>` for `source.file` and retain the original line numbers. Identical source bytes produce the same IR under different file names. Only local `kora compile` and `kora_compile` diagnostics show the input basename, such as `bad.py`, without directories. They fall back to `<source>` if the name exceeds 128 bytes, contains consecutive dots (`..`) or includes characters outside ASCII letters, digits, dots, underscores and hyphens.

The [Python parser](../src/kora/dsl/syntax.py) lowers supported syntax into intermediate representation (IR). The compiler emits JSON. The [deployment clients](interfaces.md#publish-a-graph-from-git) also read compiled YAML locally. The control plane independently validates the JSON it receives and never imports submitted Python. The approval chain requires `repo`, `rev`, local execution and Git.

For a deployment refusal, look for the node and binding in the CLI error. For example, `IR018` at `graph.nodes.triage.config.harness` means the agent needs the harness configured on that service. In a compiled document, `source.line` refers to the original source. When you submit YAML, the CLI and authoring MCP use the local YAML line for validation findings they can locate. The structured location uses `<yaml>` as its file label. If the client has no matching line, it leaves the location empty. The original graph, including its source metadata, goes to the API unchanged.

The [feedback example](../examples/feedback/graph.py) uses a single named Codex agent. Its `params` schema requires a non-empty string for each of `M1` through `M4` and rejects extra keys. Bind `data` to `$params` for the complete JSON object supplied at trigger time. Declare the response schema in `output_schema`. The compiler emits a `StructuredOutput` named `summary` and an `AgentSession` named `session`. The local runtime retains its Git provider selection, but this step needs no checkout, revision, Git result or approval.

In the [team review example](../examples/review/graph.py), bind the agent call to a variable and end the function with `node.human_input("review", result=_classify, question="Accept the classifications for this report?")`. Give the step a distinct name and a nonblank, printable question of up to 512 characters. The compiler binds the question to the agent's summary. The team installation accepts this exact two-step form with an Inbox channel, one-hour timeout and failure on expiry. Personal execution and the command approval example have separate admission rules.

The [checked review example](../examples/checked-review/README.md) adds one closed form for synthetic recorded Codex staging. Use the literal `support_topic` graph, the required `message` parameter and the exact `classify.summary` schema in [graph.py](../examples/checked-review/graph.py). Supply a topic of `billing`, `delivery` or `other` and a nonblank quote of 1 to 160 Unicode code points.

```python
proof = node.check(
    "quote_source", rule="quote_in_input.v1",
    inputs={"data": "$params", "answer": _classify.summary},
    source="data.message", quote="answer.quote",
)
node.human_input("review", result=_classify, evidence=proof.report,
                 question="Accept the topic for this request?")
```

The compiler emits a built-in command with a system `CommandResult` and a `StructuredOutput` report. The paths identify the required string fields of the two named object inputs. Missing fields, nulls, optional references and alternative paths are invalid. The generated branch consumes `quote_source.report` as the required `proof` input. Its single CEL case `inputs.proof.matched` leads to `review`. The explicit alternative leads to a terminal failure for manual source verification. Both targets depend on the branch. Only this fixed topology is accepted, including when submitting IR directly. Neither built-in starts a process.

### Keep schemas compact

The personal examples also run with [Pi](verification.md#pi-with-a-chatgpt-subscription). Set `harness="pi"` on each agent and deploy to a Pi service. All agents must match the selected harness. This applies to single agents, checked report steps, branches, comparisons and the two-step draft check. A team installation accepts one tool-free agent with an optional Inbox review. Only the recorded Codex stand admits the additional quote check and its fixed branch.

For a personal Codex or Pi graph, pass Pydantic `BaseModel` subclasses to `params` and `output_schema`. The compiler generates the JSON Schema keys, required field lists and object constraints for you. The class declarations count toward the token limit, but the generated schema does not. Keep `params` so Kora can validate input before a run.

Save this example as `graph.py` and run `kora compile graph.py --format json`. If you used the source checkout above, run `PYTHONPATH=src uv run --no-sync python -m kora compile graph.py --format json`. The compiled input schema requires a nonempty `message` string and rejects extra fields. The output schema restricts `topic` to two choices.

```python
from typing import Literal

from pydantic import BaseModel, Field

from kora import graph, node
from kora.artifacts import StructuredOutput


class Ticket(BaseModel):
    message: str = Field(min_length=1)


class Classification(BaseModel):
    topic: Literal["delivery", "billing"]


@graph(namespace="default", runtime="local", params=Ticket)
def feedback() -> None:
    _classify = node.agent(
        "triage",
        harness="codex",
        prompt="Classify the customer message as delivery or billing.",
        inputs={"data": "$params"},
        output={"summary": StructuredOutput},
        output_schema=Classification,
    )
```

The local Codex and Pi forms also accept a literal JSON schema object in `@graph(params=...)`. An explicit root type must allow an object. Omitting `params` preserves the original open object schema. The [weekly report](../examples/weekly-report/graph.py) declares its required `messages` array and describes each entry. Readers can [inspect the saved input schema](interfaces.md#start-a-published-graph) before starting a run. Keep all schema text, examples and defaults safe for namespace readers. Supply private values at run time.

Import `BaseModel` and any needed `Field` or `ConfigDict` from `pydantic`. Import `Literal` and `Optional` from `typing` as needed. Pass the class name to the graph or agent. The compiler parses the classes without executing submitted Python and generates the same validated Draft 2020-12 JSON Schema subset as for literal schemas.

The compiler inlines nested models with cycle detection, depth limits and an expanded-node budget. It sets `"additionalProperties": false` for the default `BaseModel`, `extra="forbid"` and `extra="ignore"`. It strips auto-generated titles and sorts object keys and `required` lists alphabetically. Hand-written dict schemas preserve author key order, so a model schema matches a dict schema whose keys and `required` list are already sorted.

The compiler refuses recursive models, `Any`, untyped `dict`, non-JSON types, private `_`-prefixed fields, `pattern`, `extra="allow"`, other `model_config` keys and model instances. The `kora.dsl.lower_pydantic_schema` helper exposes the same lowering for live `BaseModel` subclasses.

Avoid naming models after built-in types such as `str`, `int`, `float`, `bool` or `list`. After `class str(BaseModel)`, Python resolves a later `item: str` to that model. The static compiler still emits a string field.

Use `Field(...)` for a required field or `Field(default="value")` for a default. Combining any positional argument with `default=` gives `DSL016`. Choose field names that do not override protected `BaseModel` methods such as `model_validate` and `model_dump`.

For `gt`, `ge`, `lt`, `le` and `multiple_of`, use integer literals for large bounds on an `int`. A floating-point literal on an `int` must be a whole number with magnitude below 2⁶³. Constraints on a `float` must fit a finite double. These rules also apply to optional fields. `multiple_of` must be positive. For strings and lists, `min_length` and `max_length` accept integers from 0 through 2⁶⁴ − 1.

If the JSON spelling of a floating-point constraint on an `int` would change its whole-number value, the compiler writes the exact integer that Pydantic uses. For example, `Field(le=1797897600000000256.0)` on an `int` emits `"maximum": 1797897600000000256`. Previously published versions keep their saved schemas.

For a manual start, Kora decodes the prepared request and [validates the original parameter values](../src/kora/engine/graph_parameter_evaluation.py) against the saved schema profile. The [parameter tests](../tests/engine/test_graph_parameter_evaluation.py) cover missing values, schema references and resource limits.

A worker claim carries the original parameters and a reference to their run. Admission and replay derive the same binding from the pinned document and run. Artifact inputs keep their own immutable version bindings. A [claim](../tests/api/test_parameter_claim.py) proves input delivery. Installed execution and output publication require separate evidence.

## Choosing a step

An agent step specifies the task, available tools and expected outputs. The agent chooses how to do the work through its harness. A run can end with an answer, a saved artifact or an action in another system.

| When the workflow needs | Intended IR construct |
| --- | --- |
| A solution that requires judgment | `agent` with an explicit harness, allowed tools, inputs and expected outputs |
| A reproducible operation such as a benchmark | `command` with defined arguments, inputs, exit handling and artifacts |
| An answer, choice, additional data or approval | Optional `human_input` with an authorized respondent, [Inbox request](console.md#inbox) and expiry behavior |
| An external signal or elapsed time | `wait_event` or `timer` with a bounded wait |
| Selection based on checked data | `branch` and a checked expression |
| Several independent candidates within one job | Parallel dependencies or bounded `fan_out` |
| A reusable part of the same workflow | `subgraph` |

For a Python task, use a `command` node to run a script or module that calls the function in the worker environment (ADR-0012). Declare its inputs and outputs on the node. The scheduler dispatches the command and the worker runs the Python code.

Two parallel candidates belong to one run when they compete for one decision. A thousand queries with independent outcomes use a thousand ordinary runs of the same release. Concurrency is bounded separately. A user can cancel one query without invalidating another.

## Data flow

Declare the producing node and type of each input. Reject unknown references, cycles, incompatible types and paths that require unavailable outputs. Validate configuration after inheritance, including the selected provider capabilities. A node may narrow the enclosing tool policy. A graph cannot turn an unsupported restriction into an advisory setting.

### Compose personal graphs

Personal Codex and Pi installations accept up to 32 nodes with 1 to 32 named inputs each, within the source and token limits above. Set every agent’s `harness` to the service’s selected harness, either `"codex"` or `"pi"`. A mixed graph fails deployment at each mismatched agent. Use local Git, a manual trigger, literal prompts and object schemas. Keep each agent configuration and each transform specification within 64 KiB. Personal graphs support bounded subgraphs. Personal agents are tool-free. Omit `tool_policy`, `permission_mode`, `sandbox` and `network_policy`, including restrictive overrides. Secrets, shell commands and human steps stay unavailable. Team execution retains its separate single-agent and Inbox forms.

This graph finds matching IDs and reports whether to link a ticket or send it for review. Only the selected command runs. The final command reads that command's output.

```python
from kora import branch, graph, node, optional, select
from kora.artifacts import StructuredOutput
from pydantic import BaseModel


class Matches(BaseModel):
    ids: list[str]


class Decision(BaseModel):
    action: str


@graph(namespace="default", runtime="local")
def route_ticket():
    search = node.agent(
        "search", harness="codex", prompt="Find all matching ticket IDs.",
        inputs={"tickets": select("$params", "tickets")},
        output={"matches": StructuredOutput}, output_schema=Matches,
    )
    link = node.transform(
        "link", op="project", inputs={"matches": search.matches},
        spec={"action": {"literal": "link"}}, output_schema=Decision,
    )
    review = node.transform(
        "review", op="project", inputs={"matches": search.matches},
        spec={"action": {"literal": "review"}}, output_schema=Decision,
    )
    branch(
        "choose", inputs={"candidate": search.matches},
        when="size(inputs.candidate.ids) == 1", then=link, otherwise=review,
    )
    audit = node.transform(
        "audit", op="project", trigger_rule="none_failed_min_one_success",
        inputs={"a": optional(link.output), "b": optional(review.output)},
        spec={"action": {"coalesce": ["a.action", "b.action"]}},
        output_schema=Decision,
    )
```

Bind a whole object with `"$params"` or `producer.port`. Use `select(producer.port, "ticket.id")` to read nested object fields. Each path segment starts with an ASCII letter or underscore and continues with ASCII letters, digits or underscores. Missing fields fail the step. A present JSON `null` remains a value. A projection with no common input and output type fails compilation and deployment. For example, `Optional[str]` can supply a string when present but can never supply an integer. Kora checks the actual value at execution when the types overlap. For example, a JSON Schema `number` can supply an `integer` when the value is `7`. A fractional value such as `7.5` fails that check. A fractional literal in a projection to `integer` fails at compilation. Use unique node IDs, variable names and input keys. Forward references are allowed. Data and control dependencies together must be acyclic. In personal graphs the input binding already orders the producer before the consumer. Omit explicit `>>` edges.

A personal agent receives its resolved JSON inputs under their declared names, up to 64 KiB combined. The original single-agent and two-step examples retain their prompt formats. An agent emits `session: AgentSession` and one `StructuredOutput` named `summary` by default. A transform emits `result: CommandResult` and one `StructuredOutput` named `output` by default. Override the structured port with `output={"report": StructuredOutput}`. Give every step that produces data an `output_schema` using a literal JSON Schema or a supported model. Kora validates the result before publication.

A branch reads required structured inputs. Use `branch("choose", inputs={"m": search.matches}, cases=[("size(inputs.m.ids) == 0", empty), ("size(inputs.m.ids) == 1", link)], default=review)` for ordered cases. The first true CEL predicate wins. A target can be a node variable or a list or tuple of variables. Assign a branch to a variable to target it from another branch. Each target belongs to one group. Unselected nodes are skipped without an attempt. A case that exceeds a CEL data limit fails the branch with `cel_bound_exceeded` before a target is selected.

The default trigger is `all_success`. Use `none_failed_min_one_success` or `one_success` at a join and wrap alternative outputs in `optional(ref)` or `optional(select(ref, "field"))`. Only a legitimate branch skip omits an input. Skips propagate through required dependencies and through a join when all its predecessors skip. All predecessors must finish. The compiler rejects mandatory inputs that cannot succeed together and routes with no completed data output left for the run result. A failed or cancelled producer blocks the join even with `one_success`. A required missing field or damaged artifact fails validation.

The worker records the exact version consumed at each port. Replay verifies the stored requests, outputs, receipts, branch selections and lineage. Earlier successful runs remain readable when a newly disallowed nullable projection affects only a skipped step (including its literals) or an absent optional input to `coalesce`. Kora verifies the route, the absence of attempts on skipped steps and the inputs consumed by each executed step. The run result returns the completed sink's structured output. With multiple completed sinks it chooses the lexicographically first node ID. Usage and cost include every executed agent. See the [recorded run harness](../tests/api/personal_dag_support.py) for complete examples.

### Diagnose a failed personal step

Find the failed node, run ID and attempt ID (if present) with `kora events run_ID --json`. For a managed personal service, look up the run ID in the private `service.log` under the selected state directory (default `~/.local/share/kora/personal`). Check it before restarting the service, since a new start can replace the log. A foreground service writes diagnostics to stderr. These warnings are visible at the default log level. The public events retain their original failure reasons.

For `artifact_invalid`, match the attempt ID to `standalone.personal_artifact_invalid`. Its `reason` can identify a missing input field (`missing_field`) or an invalid join (`coalesce_requires_one_input`). Check the selected field in the first case and ensure exactly one coalesced port is present in the second. For output validation, compare the step's schema with the indicated rule. The codes are `output_schema_enum`, `output_schema_const`, `output_schema_type`, `output_schema_required`, `output_schema_additional_properties` and the fallback `output_schema_mismatch`. The warning omits rejected values and field paths.

For `cel_bound_exceeded`, find `engine.branch.failed` for the run. A `values_limit_256` reason means the projection exceeds 256 values including containers. A `bytes_limit_4096` reason means its compact JSON exceeds 4,096 UTF-8 bytes. Reduce the number of projected fields or items for the first limit and shorten the data for the second. Projection can also hit a per-container limit of 1,000 items, a per-string limit of 16,384 UTF-8 bytes or a nesting depth of 32. Other checked bounds can report `bound_exceeded`.

### Retry a step or repeat a check

For a personal agent or a built-in `node.transform` or `node.command` with `op=`, add `retry={"max_attempts": 2}`. The limit includes the first attempt and must be an integer from 1 through 3. The default retry list contains `attempt_failed`, `artifact_invalid`, `timeout` and `harness_error`. Replace it with a literal list such as `retry={"max_attempts": 3, "retry_on": ["command_failed"]}`. Only those five error classes are selectable. A retry repeats that step with its original inputs. [This example](../tests/api/test_personal_dag_retry.py) shows a three-way join waiting for one retried producer.

The fixed `cmd=["python", "-m", "kora.standalone.feedback_report"]` command runs once and rejects any explicit `retry` setting, even `max_attempts=1`. In the weekly report, configure retries on the upstream agent and omit `retry` on `rank`.

To repeat several steps together, declare a parameterless `@subgraph` before the graph. The following graph runs the seed once. Each rejected draft starts a fresh draft and check from that seed, up to two iterations. Only the accepted draft reaches publication.

```python
from kora import branch, graph, node, subgraph
from pydantic import BaseModel


class Note(BaseModel):
    text: str


class Decision(BaseModel):
    ok: bool


@subgraph
def refine_body():
    seed = node.agent(
        "seed", harness="codex", prompt="Extract the facts.",
        inputs={"data": "$params"}, output_schema=Note, attempt_invariant=True,
    )
    draft = node.agent(
        "draft", harness="codex", prompt="Write a concise draft from the facts.",
        inputs={"facts": seed.summary}, output_schema=Note,
    )
    check = node.agent(
        "check", harness="codex", prompt="Is the draft clear and complete?",
        inputs={"draft": draft.summary}, output_schema=Decision,
    )
    branch(
        "gate", inputs={"check": check.summary}, when="inputs.check.ok",
        then=accept, otherwise="$fail_attempt",
    )
    accept = node.transform(
        "accept", op="project", inputs={"note": draft.summary},
        spec={"text": "note.text"}, output_schema=Note,
    )
    return {"result": accept.output}


@graph(namespace="default", runtime="local")
def workflow():
    refined = node.subgraph("refine", body=refine_body, max_attempts=2)
    publish = node.agent(
        "publish", harness="codex", prompt="Format the approved draft.",
        inputs={"note": refined.result}, output_schema=Note,
    )
```

Call each body once with a limit of 1 through 3 iterations. Count the wrapper and every body node for every allowed iteration towards the 32-node limit. A body reads run parameters and its own outputs. An invariant step can depend only on parameters and other invariants and must finish before the branch. A later draft receives no implicit copy of a rejected draft or check.

Put one binary branch in each body and leave the outer graph branch-free. Use one complete structured output as the branch input. Route one choice to `"$fail_attempt"` and the other to a local step. Return one named, complete structured output from the terminal step of the successful route. The compiler rejects nested bodies, recursion and cycles. These controls are exclusive to personal Codex and Pi graphs.

### Built-in data operations

Use `node.transform(name, op=..., inputs=..., spec=..., output_schema=...)` or the equivalent `node.command`. Compilation and deployment check literal types and field paths against known schemas. The compiler stores the operation and canonical JSON containing the ordered input ports and spec in the native command configuration. The worker launches the pinned [built-in implementation](../src/kora/ir/transforms.py) in isolation with JSON on standard input. Input is limited to 1 MiB and output to 256 KiB. Completion order never changes the declared port order.

- `op="project"` builds an object. Each spec value is a port path, `{"literal": value}` or `{"coalesce": ["a.field", "b.field"]}`. Coalescing requires exactly one present port and reads the selected field from it. A bad mapping points to the expression in Python or to the encoded specification in `config.cmd[2]` in a compiled graph. A hint such as `spec.action` identifies the declared output field. Check its input path and output type.
- `op="merge"` takes lists. Use `spec={"mode": "intersect", "field": "ids"}` for values present in every list, `"union"` for distinct values or `"concat"` to keep repeats. The list field defaults to `items`. Set `dedup_by` to a record key to keep its first occurrence. A supplied empty list participates in the operation.
- For exact coverage, set `coverage` to the name of a reference list input. The worker excludes that list from the merge and checks for duplicate, missing and unknown IDs before deduplication. Use string IDs or records with an `id` field, configurable via `id`. Set `group_count` or `distinct_count` to a field such as `language` or `customer_id` to include counts alongside the merged list.
- `op="compare"` with `spec={"mode": "sets"}` compares two lists of unique IDs or records keyed by `id`. It returns sorted `both`, `left_only`, `right_only` and `conflicts`. Each conflict contains the ID and its source port. Only the selected key participates. Changing `sql_type` from `INT` to `TEXT` on the same `id` leaves `conflicts` empty. Compare fields per ID to detect those changes. With `spec={"mode": "winner"}`, supply at least two numeric scores or records with a numeric `score` field. Override the field using `score`. The output contains `winner` and `score`. The highest score wins, with ties going to the first declared port.

### Built-in feedback report

A typed transform can consume the fixed feedback command’s `report` port. Its input validation and pinned implementation still apply.

The [weekly report](../examples/weekly-report/graph.py) binds the command's `data` to `$params` and its `groups` to the agent's `summary`. Submit a `messages` array of objects with unique message `id`, `customer_id` and nonempty `text`. The built-in `feedback_report` command in `groups` mode supports only `billing` and `delivery`. The agent returns one group per observed topic. Python rejects unknown, repeated and missing IDs, looks up customers in the original messages and sorts by distinct customers descending, then by topic. Each count includes the matching IDs in input order. A valid ID proves membership in the batch. Checking the chosen topic still requires an independent reference.

Compilation and deployment check the agent’s `output_schema` before an agent runs. Require a `groups` array whose `items` are objects with a required `topic` property. Use `const` for one supported topic or a nonempty `enum` of distinct supported topics. For example, Pydantic’s `Literal["billing"]` produces `{"const": "billing", "type": "string"}`. If both keywords appear, the `enum` must include the `const` value and every entry must be supported. Apply the same constraints to any `prefixItems` entries. An unrestricted string or an extra topic such as `latency` fails with `IR028`. This rule applies only to the grouping command. Standalone agents, request matching and comparisons use their own schemas.

The [report process](../src/kora/standalone/report_process.py) classifies validation failures by exit status. It returns a fixed reason to the caller without printing message text, IDs or submitted topics. The worker treats these failures as invalid artifacts. [Run events](interfaces.md#errors-and-read-projections) preserve the reasons for codes 66 through 69 and show `invalid_topic` for a repeated topic. The other validation failures use `artifact_invalid` in the event history.

| Exit status | Reason | Meaning |
| --- | --- | --- |
| 65 | `invalid_report_input` | Invalid JSON, shape, size or field format |
| 66 | `invalid_topic` | Unsupported topic |
| 67 | `unknown_message_id` | Group references an ID outside the batch |
| 68 | `duplicate_message_id` | Message ID occurs twice in the input or assignment |
| 69 | `missing_message_id` | A message has no group |
| 70 | `duplicate_topic` | Multiple groups use the same topic |
| 71 | `unknown_candidate_id` | Selection references an ID outside the candidate list |
| 72 | `duplicate_candidate_id` | Candidate ID repeats in the input or within one answer |

### Choose a report from a typed answer

The [request matcher](../examples/match-request/graph.py) asks an agent to identify possible duplicate tickets. Pass `request` and `items` as separate graph parameters. `items` is an array of 1 to 1,000 objects. Each requires a unique string `id` matching `[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}`. Include fields such as `text` to give the agent material to compare. The example uses the following input.

```json
{
  "request": "My parcel has not arrived",
  "items": [
    {"id": "A", "text": "Missing order"},
    {"id": "B", "text": "Missing receipt"}
  ]
}
```

For either graph, pass the array as one JSON value. Substitute `compare_matches` for `match_request` to compare two agents.

```sh
kora trigger match_request --param 'request="My parcel has not arrived"' \
  --param 'items=[{"id":"A","text":"Missing order"},{"id":"B","text":"Missing receipt"}]'
```

The agent supplies `suggestions` to the review command through `match.summary`. This command input is an object such as `{"ids":["A","B"]}` or `{"ids":[]}`. Only `request` and `items` are needed at trigger time. The comparison command uses the same answer shape for `left` and `right`.

The author chooses the prompt, schema, node names and CEL predicate. The summary must require an `ids` array of strings. Bind the complete summary by keyword after `branch(...)`. The compiler adds a direct control dependency on the branch to both named commands. A separate data edge supplies each command with the exact same summary. The [IR check](../src/kora/ir/feedback.py) verifies both edges on submitted documents, including the unselected path.

With `{"ids":["A"]}`, the predicate `size(inputs.choice.ids) == 1` selects `link`. Its `matches` input yields `{"selected":["A"]}`. With two suggestions the other command takes `suggestions` and returns all candidate IDs for review alongside the suggested subset. Both forms run the same installed report module with its fixed command line. They reject unknown and duplicate IDs and preserve candidate order. IDs follow the same syntax as weekly report message IDs. The result records a recommendation. It neither modifies tickets nor opens an Inbox request.

The example reads the entire suggested ID list to count it. The CEL projection has a separate limit of 4,096 bytes and 256 values, including containers. Even when the input batch fits, too many suggestions can exceed this limit. The branch then fails with `cel_bound_exceeded` and neither command runs.

This report form uses one branch with a single boolean case and an explicit alternative. Both targets are terminal report commands. Reuse the graph for another list by changing the parameters, task and predicate. The team profile accepts a single agent with an optional Inbox review and rejects these report branches.

### Check a draft against the original evidence

The personal [CI triage example](../examples/ci-triage/graph.py) asks one local Codex agent to diagnose a failed job and quote the log. A second agent compares that quote with the original log and suggests what to check next. Kora checks both answers against their own object schemas. A successful run can return `supported: false`. The assessment is still a model judgment.

Bind the first call to a local variable such as `first` and use `inputs={"data": "$params"}`. On the second call use `inputs={"data": "$params", "draft": first.summary}`. The required `StructuredOutput` reference establishes execution order. Omit `>>`. The first step receives the original parameter object. The second receives one JSON object with the complete parameters under `data` and the complete first summary under `draft`. Only the graph can supply `draft`. Keep the combined canonical JSON within 64 KiB, including keys and punctuation.

Use different node names and literal prompts. The [two-step form](../src/kora/ir/agent_chain.py) preserves the original request and replay format. For other bindings, follow the [personal graph rules](#compose-personal-graphs). Both turns are tool-free. The team installation rejects this graph.

From the checkout, with a configured personal service, the following commands spend subscription usage on up to two turns. The [offline test](../tests/api/test_agent_chain.py) uses synthetic replies.

```sh
kora compile examples/ci-triage/graph.py --format json >ci-triage.json
kora deploy ci-triage.json
kora trigger ci_triage --param 'job="unit"' --param 'log="E assert 503 == 200"'
```

Use the returned run ID with `kora events run_ID`. After success, `kora result run_ID --json` returns the second answer and both turns' recorded usage. Inspect each attempt with `kora cost run_ID` and each published version with `kora artifacts run_ID`. Use the second summary's artifact ID with `kora lineage art_ID --direction upstream` to find the exact draft it consumed. See [execution and recovery](execution.md#sequential-personal-agents).

### Compare two independent answers

The personal [ticket comparison](../examples/compare-matches/graph.py) uses the same request and candidate format as the request matcher. One agent looks for a shared cause. The other looks for a shared symptom. Both receive the complete `$params` object as `data`. Each must return an object with exactly one field, `ids`, an array of strings. An empty array is valid.

Give the installed `python -m kora.standalone.feedback_report` command three required inputs. Bind `data` to `$params` and `left` and `right` to the whole `summary` outputs of two different agents. These names determine the meaning of the report even if the second agent finishes first. Use the default all-success rule and no extra edges. Each agent in this fixed comparison gets one attempt. The comparison accepts no other steps, tools or commands.

For candidates A, B and C, a left answer of B and A and a right answer of C and B produce `{"both":["B"],"left_only":["A"],"right_only":["C"]}`. Each list follows candidate order. Python rejects unknown IDs and duplicates within either answer. Agreement alone cannot prove that two tickets have the same cause.

### Check candidate measurements

Consider an illustrative SQL tuning workflow that benchmarks two candidate patches against a 100 GB baseline snapshot: one patch scans 54 GB but drops 13 orders, while the other scans 72 GB and preserves every row. Preserve the baseline snapshot identity, the candidate revision, comparison result and bytes scanned for each attempt. Compare rows including multiplicity. A successful process exit by itself does not certify row equality. Reject missing measurements, changed results and savings below the stated threshold. Select among the remaining candidates using measured bytes. A graph author must specify the behavior for ties and an empty qualifying set.

Run `uv run --no-sync python -I examples/sql_orders/compare.py` from a trusted checkout to try the [nightly orders check](../examples/sql_orders/compare.py). Three fixed SQLite queries share an in-memory database. Each call to `read_units` counts the line items it reads from the same immutable snapshot, one byte per quantity. This measures payload bytes only. The original reads 100 bytes. The inner join reads 54 but drops 13 orders without customer IDs. Filtering by day first reads 72 and keeps all 67 rows, including duplicates.

Pass `--json` to emit the same snapshot, baseline, per-candidate comparisons and winner as canonical JSON. Pass `--select` with a bounded JSON array (at most 64 KiB) of candidate comparison objects on stdin to run `select_winner` with strict schema, baseline and qualification re-checks and deterministic tie-breaking by measured bytes, SQL digest and query name. The script exits with status 1 if no query qualifies and 2 if the check fails.

The [SQL orders graph](../examples/sql_orders/graph.py) models the flagship workflow with Pydantic `BaseModel` schemas for `params` and candidate `output_schema`, two parallel `VcsRef` candidate agents (`trust_repo_config=False`), per-candidate benchmark commands running `compare.py --json` against each candidate's `VcsRef` checkout, a selector command running `compare.py --select` on the base revision, and a bound VCS approval gate with `draft=True` (lowered to `runtime.approval_channels.vcs.draft: true`) over the winning `inputs.winner.change` reference and the selector and benchmark gate digests. The compiler and authored IR checks validate this graph without weakening deployment checks: first-slice CLI, personal Codex and team Codex installations continue to refuse bound VCS approval until the bound-approval API/scheduler and draft PR runtime capabilities are enabled.

The example identifies the snapshot and each SQL text by SHA-256. Among exact matches saving at least 20%, tie-breaking follows measured bytes, SQL digest and query name. The [SQL design fixture](../knowledge/specs/examples/sql-optimization.ir.yaml) uses a separate CPU benchmark.

The [local Git tests](../tests/plugins/vcs/test_sql_orders_revision.py) use Git 2.43 or later. They check out the same commit twice and match each prepared SQL file byte for byte against the fixed queries before measuring them. The executor refuses to publish another commit with the winner's authorization, even if the SQL is identical. If the branch in the disposable repository advances after publication, retrying the original publication leaves the new commit intact and reports a conflict even when both trees are identical.

Run `uv run --no-sync pytest -q tests/plugins/runtime/local/test_sql_orders_command.py` to [check each prepared commit with LocalRuntime](../tests/plugins/runtime/local/test_sql_orders_command.py). The supervisor checks out the pinned commit. The command loads the checker from the trusted source tree outside the candidate directory. It measures the baseline and one candidate only if the bytes of `orders.sql` match a known patch. The test verifies both captured streams against the command result and compares the snapshot, SQL digests and measurements. A wrong commit prevents launch. Editing the measured byte count invalidates the capture. This exercise uses unprotected local checkouts and temporary captures. It does not run an installed graph, persist artifacts or grant approval.

A reviewer who finds a lost order adds a regression input to the graph's tests and ships a new version. Earlier runs keep their original evidence. The stronger test applies when a run selects the new version.

## Validation

Validate the document envelope before evaluating its contents. Resolve the complete type and schema closure under fixed bounds. Freeze the definitions needed for later validation with the deployed version. Limit reference resolution to declared sources. Never fetch arbitrary schemas on demand. ADR-0027 requires the same effective checks across authoring, deployment and execution. A provider validating an isolated fragment cannot establish the validity of the whole output.

### Data bounds, cost and evaluation

The [CEL checker](../src/kora/cel/) computes estimates from types and data bounds. The [evaluator](../src/kora/cel_eval/) runs checked expressions. Reject missing required bounds, excessive estimates and values that violate their checked envelope. Stored estimates belong to the execution semantics used for that release. Changing the charging rules or data bounds after durable use requires a distinct semantics identity.

The steps budget is **100,000,000,000,000 logical charge units**.
The memory budget remains **16 MiB (16,777,216 logical estimated bytes)**.
These are logical limits. Neither measures wall time or process RSS.

The observed coarse regression target is **100 ms per evaluation interval** on the reference CI runner. The historical comparison said each interval must be at most 100,000,000 ns. Preserve every timing observation and flag exceedances as diagnostics. Run ten cases in fresh children, with one cold miss and three warm hits each. Measure binding through delivery, including compilation on a miss. Keep exact result, resource and logical assertions, ten-second child deadlines and the 240-second suite watchdog.

### Evaluation errors

Preserve the expression location and a safe diagnostic. A branch that exceeds a CEL data limit during projection or evaluation fails with `cel_bound_exceeded`. Other branch evaluation errors and `approve_when` evaluation errors fail the node with `config_error`. None of these errors grants approval. A `retry.predicate` error preserves the original failure and prevents a retry. For `match` or `until`, record the error and keep waiting unless the error is `projection_unavailable`, which fails the node with `config_error`. The [cost regression tests](../tests/cel/test_cel_cost_regression.py) read the preceding budget and compare it to the implementation.

## Contract sources

- [Compiled graph schema](../knowledge/specs/ir.schema.json), [scenario schema](../knowledge/specs/scenario.schema.json) and [worked inputs](../knowledge/specs/examples/).
- [Artifact schemas and vectors](../knowledge/specs/artifacts/) and [IR tests](../tests/ir/).
- [Deployment route](../src/kora/api/graph_deployment_route.py) and [version registration tests](../tests/api/test_graph_deployment.py).

### Schema navigation

Check the definition of a node's trigger rule when changing readiness. The eight declarations belong to [agent](../knowledge/specs/ir.schema.json#/$defs/AgentNode/properties/trigger_rule), [command](../knowledge/specs/ir.schema.json#/$defs/CommandNode/properties/trigger_rule), [human input](../knowledge/specs/ir.schema.json#/$defs/HumanInputNode/properties/trigger_rule), [event wait](../knowledge/specs/ir.schema.json#/$defs/WaitEventNode/properties/trigger_rule), [timer](../knowledge/specs/ir.schema.json#/$defs/TimerNode/properties/trigger_rule), [branch](../knowledge/specs/ir.schema.json#/$defs/BranchNode/properties/trigger_rule), [fan-out](../knowledge/specs/ir.schema.json#/$defs/FanOutNode/properties/trigger_rule) and [subgraph](../knowledge/specs/ir.schema.json#/$defs/SubgraphNode/properties/trigger_rule) nodes.

Use [target identity](../knowledge/specs/ir.schema.json#/$defs/TargetConfig) and [overlap](../knowledge/specs/ir.schema.json#/$defs/Graph/properties/overlap) when changing admission. Use [fan-out](../knowledge/specs/ir.schema.json#/$defs/FanOutConfig) and [collected outputs](../knowledge/specs/ir.schema.json#/$defs/OutputDecl/properties/collect) for expansion and aggregation. Verify the declared [timeout](../knowledge/specs/ir.schema.json#/$defs/NodeLimits/properties/timeout) before changing deadline inheritance.
