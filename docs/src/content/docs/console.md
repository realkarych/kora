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

![Runs tab with filters showing feedback and weekly_report succeeded and ci_triage running.](../../../public/screens/runs-light.png)

*The **Runs** tab with filters showing `feedback` and `weekly_report` succeeded alongside a running `ci_triage` run.*

## Check why a branch was skipped

Click a run to open the exact version of the graph that ran. Active runs refresh every 2.5 seconds. Click any step to see its status, error reason, and links to neighbors. On a branch step, click **View branch decision** to see which path ran and why the other stayed skipped.

![Completed route_ticket graph with the choose branch panel open showing link succeeded and review skipped.](../../../public/screens/console-light.png)

*A completed `route_ticket` run with the `choose` panel open, `link` succeeded, and `review` skipped.*

For **Waiting · reason unknown**, check **Events** for the same step. After `wait.opened`, look for `wait.resolved` or `wait.timed_out`. A step can also wait for the worker because a Personal service runs one attempt at a time. A confirmed review request shows **Waiting for review**. [Read the run events](./runs.md).

To inspect an attempt, open **Inspect step and attempts**, pick an attempt, and click **Show attempt trace** to open the trace outline. If **Show validation diagnosis** appears, click it to load **Validation diagnosis**. Separately, when **Show prompt & inputs** is available, click it to load **Rendered Kora prompt** and **Resolved inputs**.

## Check saved output, cost, and cancellation

On a successful run, look for **Succeeded** next to the graph name. Open **Output JSON** or the **Feedback report** table. Expand **IDs** for the full run ID, graph version ID and final attempt ID when available. **Inputs** shows parameters up to 16 KiB and 32 levels. **Version** shows the input schema.

![Saved Feedback report table for weekly_report with 2 unique customers for delivery across M1, M3, M4 and 1 for billing on M2.](../../../public/screens/result-light.png)

*The saved **Feedback report** table from `weekly_report`, counting 2 unique customers for `delivery` across `M1`, `M3`, and `M4` and 1 for `billing` on `M2`.*

Follow **Cost and actions ↓** to the **Cost** section to view tokens across every attempt, including failed retries and cancelled steps (personal subscriptions show no USD estimate). To stop a running job, click **Preview cancellation** and then **Confirm run cancellation**.

## Launch a pinned version in Graphs

Open **Graphs**, pick a graph, and verify the version badge (`v1`). Enter each parameter as valid JSON (put strings in double quotes), then click **Start run**.

![Graphs launch form for feedback v1 pinned with four JSON string parameters M1 through M4 including My parcel is missing.](../../../public/screens/launch-light.png)

*Launching `feedback` on `v1` with four JSON string parameters `M1` through `M4`, including `"My parcel is missing."`.*

For matching terminal commands, see [Runs, costs, and traces](./runs.md).
