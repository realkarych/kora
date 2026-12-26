---
title: "Examples"
description: "Pick and run checked-in Kora examples on a local Mac, offline with Python, or on a team server."
sidebar: { label: "Examples" }
---

Every example lives inside your local Kora repository (`$HOME/src/kora`). Local Mac examples default to `harness="codex"`. If you run `kora up --pi`, copy the file and change every `harness="codex"` to `harness="pi"`.

## Examples by goal

| Example | What it shows | Where it runs |
| --- | --- | --- |
| [`feedback`](https://github.com/realkarych/kora/blob/master/examples/feedback/graph.py) | Single agent labeling `M1`..`M4` as `delivery` or `billing` | Local Mac (`kora up`) |
| [`weekly_report`](https://github.com/realkarych/kora/blob/master/examples/weekly-report/README.md) | Agent grouping plus Python check ranking topics by unique customers | Local Mac (`kora up`) |
| [`ci_triage`](https://github.com/realkarych/kora/blob/master/examples/ci-triage/graph.py) | Two-agent chain where the second agent checks the first log quote | Local Mac (`kora up`) |
| [`match_request`](https://github.com/realkarych/kora/blob/master/examples/match-request/graph.py) | CEL branch routing one match to `link` and other counts to `review` | Local Mac (`kora up`) |
| [`compare_matches`](https://github.com/realkarych/kora/blob/master/examples/compare-matches/README.md) | Two agents compared by cause and symptom plus model-free list intersection | Local Mac (`kora up`) |
| [`walking-skeleton`](https://github.com/realkarych/kora/blob/master/examples/walking-skeleton/graph.py) | Static compile of an agent, command gate, and CLI approval | Offline compile (macOS, Linux) |
| [`sql_orders`](https://github.com/realkarych/kora/blob/master/examples/sql_orders/graph.py) | Two-candidate SQL benchmark and bound VCS approval plus offline SQLite check | Offline compile and Python script |
| [`checked-review`](https://github.com/realkarych/kora/blob/master/examples/checked-review/README.md) | Interactive offline rehearsal of quote checks on support and CI cases | Offline Python script |
| [`review`](https://github.com/realkarych/kora/blob/master/examples/review/graph.py) | Single agent followed by a `node.human_input` Inbox review | Team server |
| [`support-topic` evals](https://github.com/realkarych/kora/blob/master/examples/support-topic/evals/README.md) | Protected team graph using recorded Codex responses and a synthetic A/B queue | Local team stand (recorded responses) |

## Try live examples on a Mac

Make sure your local Codex service is running (`kora up --codex "$HOME/.local/share/kora/codex/0.179.0/codex"`). Each new `kora run` uses your Codex or Pi subscription quota.

### Weekly report with customer deduplication

`weekly_report` pairs an agent (`triage`) with the built-in `feedback_report` step (`rank`). Python rejects invented, missing, or duplicate message IDs and counts unique `customer_id` values per topic (`groups` mode accepts only `billing` and `delivery`).

In this batch, customer `C1` sends two delivery complaints (`M1` and `M3`), `C3` sends `M4`, and `C2` sends one billing message (`M2`).

```sh
cd "$HOME/src/kora"
kora run examples/weekly-report/graph.py \
  --idempotency-key weekly-001 \
  --param 'messages=[{"id":"M1","customer_id":"C1","text":"My parcel is late."},{"id":"M2","customer_id":"C2","text":"I was billed twice."},{"id":"M3","customer_id":"C1","text":"Still waiting for my parcel."},{"id":"M4","customer_id":"C3","text":"My shipment never arrived."}]' \
  --json
```

Check `node_path` (`"rank"`) and `output.topics`. Expect `delivery` first with `customers` equal to `2` across `M1`, `M3`, and `M4`, and `billing` second with `customers` equal to `1` on `M2`. Opening the run in [the web console](./console.md) displays this output as the **Feedback report** table. For scheduled runs, see [`examples/friday-report/README.md`](https://github.com/realkarych/kora/blob/master/examples/friday-report/README.md) and [Weekly schedules](./automation.md).

### Two-agent CI triage

`ci_triage` runs `triage` to classify a failed CI log and quote one line, then passes the original inputs and `triage.summary` to `check_evidence` (up to two agent turns).

```sh
cd "$HOME/src/kora"
kora run examples/ci-triage/graph.py \
  --idempotency-key triage-001 \
  --param 'job="unit"' \
  --param 'log="FAILED tests/test_api.py::test_health - AssertionError: assert 503 == 200"' \
  --json
```

Check `node_path` (`"check_evidence"`) and `output` (`supported` and `next_step`). A run can succeed structurally with `"supported": false`, so read the values directly.

To inspect the draft `check_evidence` consumed, export `KORA_STATE_DIR` (skip that line if `KORA_URL` and `KORA_TOKEN` are set), list the run's artifacts, and follow upstream lineage from `check_evidence`'s `StructuredOutput` ID.

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
kora artifacts run_ID
kora lineage art_ID --direction upstream
```

## Try offline exercises without a model

Run the interactive quote-verification rehearsal from `$HOME/src/kora` using your installed Kora Python environment. It requires no running service, sign-in, or subscription.

```sh
cd "$HOME/src/kora"
"$HOME/.local/share/kora/app/bin/python" -I -B examples/checked-review/rehearse.py
```

To build your own multi-step transforms and branches, continue to [Build a multi-step graph](./graphs.md) and [Python DSL](./dsl.md).
