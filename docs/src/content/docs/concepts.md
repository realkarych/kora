---
title: "How a run works"
description: "Follow classify_support from graph.py and run parameters to versions (gv_), runs (run_), attempts (att_), and artifacts (art_)."
sidebar: { label: "How a run works" }
---

Plain `kora run` prints only the answer JSON. Running `classify_support` from the [first tutorial](./first-graph.md) with `--json` includes `run_`, `gv_`, and the final step's `att_` ID. After setting `KORA_STATE_DIR`, `kora events run_ID` prints a page of saved events with `att_` IDs (use `--cursor` to read older pages).

## Source file, graph ID, version, and namespace

**Does Kora execute my `graph.py` file?** No. Kora reads the file, checks the schemas, and publishes an immutable version (`gv_...`) of `classify_support` in a namespace (`default` locally). At launch, Kora checks the run parameters against `SupportMessage`. The `classify` step reads them through `Input("data", PARAMS)`. Kora checks the agent’s JSON answer against `TopicResult`.

**If I edit the prompt later, does old history change?** No. Each `run_` keeps the `gv_` version and parameters it started with. Editing `graph.py` and deploying it again creates a new `gv_` version for future runs. See [Releases and rollback](./releases.md) to pin versions or switch defaults.

## Replays, new runs, and retries

**What happens if I send the same request twice?** Repeating `--idempotency-key support-001` with the same parameters returns the original `run_` without calling the model again. Reusing `support-001` with different parameters fails with `API004`.

**Why does one run sometimes have several `att_` IDs?** Sending a new key (`support-002`) starts a second `run_`. Retrying the `classify` node stays inside the same `run_` and creates a new attempt (`att_...`).

## <span id="status-artifacts-usage-and-failures"></span>How to read a run result

**Does `succeeded` mean the label is right?** No. `succeeded` only means `classify` finished and returned JSON matching `TopicResult`. Kora checks the shape and allowed values, while you still judge whether `"delivery"` is the right topic for the message.

Kora records events for each attempt, stores published outputs as artifacts (`art_...`), and saves token usage when the agent reports it. Failed attempts can also consume tokens. If a run fails, `kora result` refuses to return an answer, so you inspect events, attempt prompts, artifacts, and saved inputs in [Runs](./runs.md) or [the web console](./console.md).

## Quick lookup

| Identifier | What it names |
| --- | --- |
| `default` | Namespace separating graphs, runs, and access |
| `classify_support` | Graph ID inside a namespace |
| `gv_...` | One immutable compiled version of `graph.py` |
| `run_...` | One execution of a `gv_` version with saved parameters |
| `classify` | Node ID inside the graph |
| `att_...` | One execution attempt of a node inside a run |
| `art_...` | Saved immutable output such as `summary` or `session` |
| `PARAMS` | The constant you import from `kora.dsl` to read the run’s validated JSON parameters |
