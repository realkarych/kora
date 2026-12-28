---
title: "Fix the test and improve the graph"
description: "Compare sleep with a bounded wait. Turn a rejected checkout fix into a regression case for a separately reviewed graph change."
sidebar: { label: "Improve the graph", attrs: { data-lesson: "4" } }
hero:
  tagline: "We reproduced the race. The test passes when the order is ready immediately and fails when the update arrives later. Would a two-second pause fix it?"
---

The examples show the results of a [check with a virtual clock](https://github.com/realkarych/kora/blob/master/examples/flaky-test/README.md#compare-the-two-edits). Switching times calls no model, changes no files and opens no pull requests.

## First change · Fix the test

The first graph only chose where to look. A [separate repair graph](https://github.com/realkarych/kora/blob/master/examples/flaky-test/review.py) proposes an edit. A two-second sleep fits its schema but fails when the update takes three seconds.

Wait for the event before reading the banner. Keep the original assertion so a stale banner still fails the test.

```python
order.wait_for_update(timeout=4)
```

Why not sleep for four seconds? That passes all four ordinary cases. It also slows down fast orders and hides the missing event behind a misleading assertion failure.

## Second change · Keep the lesson

Confirm the failed proposal with a reviewer. Save it as a regression case. In a [separate review](https://github.com/realkarych/kora/tree/master/examples/flaky-test/learning), narrow the actions the repair graph can propose.

```text
-    action: Literal["sleep", "wait_for_update"]
+    action: Literal["wait_for_update"]
```

Compare both versions on the same cases. The new schema should reject every fixed delay. The checker should still reject short waits, report a missing event and catch a stale banner. Review and release the graph separately from the test fix. Now you have a reliable checkout test and a rule that rejects this bad fix on every run of the new version.

**Does this step still need an agent?** Of eight possible edits, only the four-second wait passes. A script could apply it. The next unfamiliar failure may still need an agent to investigate.

<details>
<summary>Did the team save time?</summary>

In a [synthetic pilot](https://github.com/realkarych/kora/tree/master/examples/outcomes), each group accepted 9 fixes in 12 tasks. Human effort per accepted fix was 80 minutes with Kora and 100 with the usual process. One failure returned in the Kora group and two runs lacked complete pricing. It’s too early to claim savings.

</details>

## Take it to your project

Pick a recurring failure and save a short, sanitized log. Write down the next action and what would prove it’s right. [Write a graph from scratch](./first-graph.md), [compare saved results](./compare.md) or [arrange a team review](./team.md).

## Repeat the check offline

[Download the v0.1.3 lesson files](https://github.com/realkarych/kora/archive/refs/tags/v0.1.3.zip). From the extracted root with the [development environment](https://github.com/realkarych/kora/blob/v0.1.3/design/verification.md#local-checks) prepared, use the recorded inputs. Run the commands separately. The sleep proposal fails with exit 1. The bounded wait passes with exit 0.

```sh
uv run --offline --no-sync python -I -B examples/flaky-test/check.py --params
uv run --offline --no-sync python -I -B examples/flaky-test/check.py < examples/flaky-test/sleep.json
uv run --offline --no-sync python -I -B examples/flaky-test/check.py < examples/flaky-test/wait.json
```
