---
title: "Schedule weekly runs"
description: "Set, verify, pause, and resume a pinned weekly schedule for a deployed Kora graph."
sidebar: { label: "Weekly schedules" }
---

Schedule a pinned `gv_` version of `classify_support` to run every Friday with fixed inputs. A [signed webhook](./webhooks.md) starts the current default version when a delivery arrives. Both options work with Personal and the [local Team worker](./team-setup.md).

## Register a weekly schedule

Test the graph manually before scheduling it. Each accepted run can consume model quota.

- **Personal** — Keep the personal service running. Use the operator CLI credential for `set`, `pause` and `resume`. The initial MCP credential can only read schedules.
- **Team** — Keep `kora serve-team` and its worker running. Connect with a [Team CLI token](./team.md). **Operator** can change schedules and **Viewer** can inspect them. Each occurrence checks the owner's current Operator grant, worker availability and the enabled graph account. The schedule continues after the eight-hour token expires. Pause it to stop future runs.

Choose the connection for your installation first. For a personal service use `export KORA_STATE_DIR="$HOME/.local/share/kora/personal"`. For Team use `KORA_URL`, `KORA_TOKEN` and `KORA_NAMESPACE`. Look up the active `graph_version_id` and substitute it for `gv_id`. Supply the day (`mon` to `sun`), 24-hour time, IANA time zone and fixed inputs.

```sh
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
