---
title: "How a run works"
description: "How Kora connects graph.py, gv_ versions, run_ executions, att_ attempts, art_ artifacts, and $params using classify_support."
sidebar: { label: "How a run works" }
---

Plain `kora run` prints only the answer JSON. Running `classify_support` from the [first tutorial](./first-graph.md) with `--json` includes `run_`, `gv_`, and the final step's `att_` ID. After setting `KORA_STATE_DIR`, `kora events run_ID` prints a page of saved events with `att_` IDs (use `--cursor` to read older pages).

## Source file, graph ID, version, and namespace

**Does Kora execute my `graph.py` file?** No. Kora parses `graph.py` statically, checks its schemas, and deploys an immutable version (`gv_...`) under the graph ID `classify_support` inside a namespace (`default` locally). When you start `classify_support`, Kora validates `$params` against `SupportMessage`, runs the `classify` node, and validates the agent's JSON against `TopicResult`.

**If I edit the prompt later, does old history change?** No. Every `run_` pins one `gv_` version and snapshots its `$params` when accepted. Changing `graph.py` and deploying again creates a new `gv_` version for future runs and leaves earlier runs untouched. See [Releases and rollback](./releases.md) to pin versions or switch defaults.

## Replays, new runs, and retries

**What happens if I send the same request twice?** Repeating `--idempotency-key support-001` with the same `$params` returns the original `run_` without calling the model again. Reusing `support-001` with different parameters fails with `API004`.

**Why does one run sometimes have several `att_` IDs?** Sending a new key (`support-002`) starts a second `run_`. Retrying the `classify` node stays inside the same `run_` and creates a new attempt (`att_...`).

## How to read a run result

**Does `succeeded` mean the label is right?** No. `succeeded` only means `classify` finished and returned JSON matching `TopicResult`. Kora checks the shape and allowed values, while you still judge whether `"delivery"` is the right topic for the message.

Kora records events for each attempt, stores published outputs as artifacts (`art_...`), and saves token usage when the agent reports it. Failed attempts can also consume tokens. If a run fails, `kora result` refuses to return an answer, so you inspect events, attempt prompts, artifacts, and saved inputs in [Runs](./runs.md) or [the web console](./console.md).

## Quick lookup

| Identifier | What it names |
| --- | --- |
| `default` | Namespace separating graphs, runs, and access |
| `classify_support` | Graph ID inside a namespace |
| `gv_...` | One immutable compiled version of `graph.py` |
| `run_...` | One execution of a `gv_` version with saved `$params` |
| `classify` | Node ID inside the graph |
| `att_...` | One execution attempt of a node inside a run |
| `art_...` | Saved immutable output such as `summary` or `session` |
| `$params` | Validated JSON inputs bound to a run |
