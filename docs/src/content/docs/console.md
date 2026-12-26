---
title: "Use the web console"
description: "Filter runs, inspect branch decisions and attempt prompts, check saved outputs, and launch pinned graph versions in the Kora console."
sidebar: { label: "Web console" }
---

After running a graph, open the local web console (`http://127.0.0.1:<port>`) with a single-use link. On a team server, open its HTTPS URL and click **Sign in with OIDC**.

Open the console home screen.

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

To inspect an attempt, open **Inspect step and attempts**, pick an attempt, and click **Show attempt trace** to open the trace outline. If **Show validation diagnosis** appears, click it to load **Validation diagnosis**. Separately, when **Show prompt & inputs** is available, click it to load **Rendered Kora prompt** and **Resolved inputs**.

## Check saved output, cost, and cancellation

Once a run finishes, **Run summary** shows **Output JSON**, or a **Feedback report** table for report graphs. Use **Inputs** and **Version** in the toolbar to check submitted parameters (the preview omits parameters over 16 KiB or 32 levels deep) and the version's input schema.

![Saved Feedback report table for weekly_report with 2 unique customers for delivery across M1, M3, M4 and 1 for billing on M2.](../../../public/screens/result-light.png)

*The saved **Feedback report** table from `weekly_report`, counting 2 unique customers for `delivery` across `M1`, `M3`, and `M4` and 1 for `billing` on `M2`.*

Click **Cost** in the toolbar to view tokens across every attempt, including failed retries and cancelled steps (personal subscriptions show no USD estimate). To stop a running job, click **Preview cancellation** and then **Confirm run cancellation**.

## Launch a pinned version in Graphs

Open **Graphs**, pick a graph, and verify the version badge (`v1`). Enter each parameter as valid JSON (put strings in double quotes), then click **Start run**.

![Graphs launch form for feedback v1 pinned with four JSON string parameters M1 through M4 including My parcel is missing.](../../../public/screens/launch-light.png)

*Launching `feedback` on `v1` with four JSON string parameters `M1` through `M4`, including `"My parcel is missing."`.*

For matching terminal commands, see [Runs, costs, and traces](./runs.md).
