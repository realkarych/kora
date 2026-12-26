---
title: "Schedule weekly runs"
description: "Set, verify, pause, and resume a pinned weekly schedule for a deployed Kora graph."
sidebar: { label: "Weekly schedules" }
---

To run a checked version of `classify_support` automatically every Friday morning with fixed inputs, register a weekly schedule against its pinned `gv_` ID. Keep the personal service (`kora setup`, `kora up`, or `kora api`) running so its scheduler can fire on time. For HTTP-triggered runs, see [Local webhooks](./webhooks.md).

## Register a weekly schedule

In personal mode, `schedule set`, `pause`, and `resume` require the operator CLI token (`KORA_STATE_DIR` or explicit `KORA_URL` and `KORA_TOKEN`). The initial `KORA_MCP_TOKEN` can only read schedules with `show`. Each scheduled fire starts a new run and uses your model subscription, so test one manual run first.

From any terminal, look up the active `graph_version_id`, set `gv_id` to that value, and register the schedule. Pass all four required options (`--graph-version`, `--day` from `mon` to `sun`, 24-hour `--time`, and an IANA `--timezone`) plus your fixed `--param` values.

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
kora launchable-graphs classify_support --json
gv_id="gv_01J00000000000000000000001"
kora schedule set classify_support \
  --graph-version "$gv_id" \
  --day fri --time 09:00 --timezone Europe/Moscow \
  --param 'message="Weekly synthetic parcel delivery check."' \
  --json
```

Use non-secret inputs because command arguments can appear in local process lists. Every Friday at `09:00` in `Europe/Moscow`, Kora sends the same parameters to `$gv_id`.

Check three fields in the JSON output.

- `items[0].graph_version` matches `$gv_id`.
- `items[0].paused` is `false`.
- `items[0].next_fire_at` shows the next UTC fire time (`06:00:00.000000Z` for `09:00` in `Europe/Moscow`), and `items[0].last` is `null` before the first run.

Deploying a newer version or changing the default leaves this schedule pinned to `$gv_id` until you run `kora schedule set` again.

## Check the latest scheduled run

After the scheduled time passes, inspect the last outcome.

```sh
kora schedule show classify_support --json
```

Check `items[0].last` for `"outcome": "accepted"`, the pinned `graph_version`, and a fresh `run_id`. If overlap or backlog limits blocked the fire, `outcome` is `"skipped"` or `"rejected"` with a `reason`. Inspect the accepted run with `kora events "$run_id"` and `kora result "$run_id" --json`.

## Pause, update, and resume

Pause the schedule to stop future triggers while keeping your settings. Previously accepted runs still finish.

```sh
kora schedule pause classify_support --json
```

Confirm `"paused": true` and `"next_fire_at": null`. Running `kora schedule set` on a paused schedule saves the new version, time, or inputs and keeps `"paused": true` until you resume it.

```sh
kora schedule resume classify_support --json
```

Confirm `"paused": false` and a future UTC timestamp in `next_fire_at`. For a complete weekly report walkthrough using CLI scheduling and MCP reads, see [`examples/friday-report/README.md`](https://github.com/realkarych/kora/blob/master/examples/friday-report/README.md).
