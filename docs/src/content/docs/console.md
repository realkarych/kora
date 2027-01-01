---
title: "Use the web console"
description: "Filter runs, inspect branch decisions and attempt prompts, check saved outputs, and launch pinned graph versions in the Kora console."
sidebar: { label: "Web console" }
---

[Find a saved run](#find-runs-with-filters) · [Recover an answer](./runs.md#lost) · [Find a patch](./coding.md#patch) · [Check cost](./runs.md#cost) · [Wrong answer](./runs.md#wrong) · [403 API005](./troubleshoot.md#access) · [Stop a run](./runs.md#stop)

## Manage Team access tokens

Open the Team HTTPS address and choose **Sign in with OIDC**. On **Your session**, open **Access tokens** beside your account. Personal consoles omit this panel. If you used a CLI link, sign in directly with OIDC first.

| Action | What to do |
| --- | --- |
| Create | Choose **Create CLI token** (`KORA_TOKEN`) or **Create MCP token** (`KORA_MCP_TOKEN`). Use **Copy token** before leaving the panel. The value appears once and expires after 8 hours. |
| List | Check the purpose, ID, creation time and expiry of each active token. **Older tokens** continues past 100 entries. **Refresh tokens** returns to the first page. |
| Revoke | Match the ID and choose **Revoke → Confirm revocation**. Clients using that token lose access immediately. |

If a change was interrupted, refresh the list before retrying. Revoke any token whose value you missed. See [Team use](./team.md) to connect the CLI.

## Open a personal session

Use a single-use link to open the local console (`http://127.0.0.1:<port>`).

By default `kora open` uses the system browser. Use `kora open --browser chrome` to override `KORA_BROWSER` for one invocation. On macOS choose `chrome`, `arc`, `safari`, `firefox` or an application name. On Linux use an executable name on `PATH`. Both support absolute paths. Supply only a trusted browser without arguments. `kora open --no-open` prints only the one-time sign-in URL, including when you specify a run. Keep it out of logs and chat.

Open the console home screen from the terminal.

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
kora open
```

Or jump straight to one run (with `KORA_STATE_DIR` already set).

```sh
kora open run_ID
```

The four screenshots below show the real console UI with synthetic data from separate example graphs.

## Find runs with filters

Open **Runs** next to `default`. Runs appear newest first with status, version, and IDs. Filter by **Graph**, **Status**, or UTC time range, then click **Apply filters**. The list does not auto-refresh, so click **Refresh** to load new runs.

The list includes runs created at **From (UTC)** and excludes those created at **Before (UTC)**. Rows show local creation times. When local time differs from UTC, collapse the filters to see the local date, time, and offset beside each UTC bound.

![Runs tab with filters showing feedback and weekly_report succeeded and ci_triage running.](../../../public/screens/runs-light.png)

*The **Runs** tab with filters showing `feedback` and `weekly_report` succeeded alongside a running `ci_triage` run.*

## Check why a branch was skipped

Click a run to open the exact version of the graph that ran. Active runs refresh every 2.5 seconds. Click any step to see its status, error reason, and links to neighbors. On a branch step, click **View branch decision** to see which path ran and why the other stayed skipped.

![Completed route_ticket graph with the choose branch panel open showing link succeeded and review skipped.](../../../public/screens/console-light.png)

*A completed `route_ticket` run with the `choose` panel open, `link` succeeded, and `review` skipped.*

Select a waiting step to see the reason Kora recorded **when the wait started**. **Waiting · limit at start** means a concurrency limit had been reached (`concurrency_limit`). **Waiting · recovery at start** means an earlier attempt required recovery (`execution_recovery`). Check newer **Events** for progress. The cause may have changed.

For **Waiting · reason unknown**, check **Events** for the same step. After `wait.opened`, look for `wait.resolved` or `wait.timed_out`. A confirmed review request shows **Waiting for review**. On Team, check dependencies and ask the operator to check the worker. [Read the run events](./runs.md).

If this page shows no state for the selected step, choose **Earlier event page** in the step panel when available. Each click loads one earlier page and keeps the step selected. Use **Latest event page** to return to the newest events.

In the step panel, click **Inspect step and attempts** (sometimes shortened to **Inspect**). Pick an attempt and click **Show attempt trace**. If available, **Show validation diagnosis** opens **Validation diagnosis** and **Show prompt & inputs** opens **Rendered Kora prompt** and **Resolved inputs**. For a command with no model data, a **Command step** note replaces the empty fields. You can still see the status and any **Timing** rows. Look for saved command output in the artifacts for that attempt or run.

Under **Timing**, **Start** is the offset from the earliest verified span start. If a row has an arrow, expand it to read the exact offset and duration in milliseconds, down to the microsecond.

## Check saved output, cost, and cancellation

On a successful run, look for **Succeeded** next to the graph name. Expand **IDs** for the full run ID, graph version ID and final attempt ID when available. Read **Output JSON** below the graph or steps. If you see a **Feedback report** table, expand **Output JSON** below it to check the same data.

![Saved Feedback report table for weekly_report with 2 unique customers for delivery across M1, M3, M4 and 1 for billing on M2.](../../../public/screens/result-light.png)

*The saved **Feedback report** table from `weekly_report`, counting 2 unique customers for `delivery` across `M1`, `M3`, and `M4` and 1 for `billing` on `M2`.*

Use the toolbar above the graph or steps. On narrow screens, open **More** to find **Inputs** and **Cost**.

- **Inputs** shows parameters up to 16 KiB and 32 levels deep. Choose **More → Version** for the published input schema.
- **Cost** shows recorded token usage by attempt, including failed retries and cancelled steps. Personal subscriptions have no USD estimate.
- To stop an active run, choose **More → Preview cancellation**. Check the run ID and affected steps and attempts before clicking **Confirm run cancellation**.

On `master` after v0.1.3, open **More → Task waits and process review** to [set up the AI judge](./improve.md#set-up-an-ai-judge) for your assessments. To compare a protected classifier against its candidate on a recorded Team installation, use [Team paired evaluations](./compare.md#team-paired-evaluations-and-experiments).

In **Quality vs Cost**, the plot starts on **Cost USD** when any graph variant has a price. Without graph prices, it uses **Tokens** or **Latency (ms)** when available, preferring the measure with more data. Missing values appear separately from zero. Change **Horizontal axis** to compare another measure. Only **Cost USD** shows the Pareto frontier. Select a letter or card for the exact mean latency in milliseconds.

On Team (`master` after v0.1.3), find **Git patches** in the run or inspect one attempt. Expand **SHA-256** to compare the full digest and base commit. **No changes** means a zero-byte patch. **Download patch** saves a verified copy for manual review. For access, expiry and the original worker file, see [Get a Team patch](./coding.md#team-patches).

## Launch a pinned version in Graphs

Open **Graphs**, pick a graph, and verify the version badge (`v1`). Enter each parameter as valid JSON (put strings in double quotes), then click **Start run**.

![Graphs launch form for feedback v1 pinned with four JSON string parameters M1 through M4 including My parcel is missing.](../../../public/screens/launch-light.png)

*Launching `feedback` on `v1` with four JSON string parameters `M1` through `M4`, including `"My parcel is missing."`.*

For matching terminal commands, see [Runs, costs, and traces](./runs.md).
