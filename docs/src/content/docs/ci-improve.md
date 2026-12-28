---
title: "Fix the test and improve the graph"
description: "Compare sleep with a bounded wait. Turn a rejected checkout fix into a regression case for a separately reviewed graph change."
sidebar: { label: "Improve the graph", attrs: { data-lesson: "4" } }
hero:
  tagline: "We reproduced the race. The test passes when the order is ready immediately and fails when the update arrives later. Would a two-second pause fix it?"
---

The examples show the results of a [check with a virtual clock](https://github.com/realkarych/kora/blob/master/examples/flaky-test/README.md#compare-the-two-edits). Switching times calls no model, changes no files and opens no pull requests.

## First change · Fix the test

The diagnosis graph `ci_decision` only chose where to look. A [separate repair graph](https://github.com/realkarych/kora/blob/master/examples/flaky-test/graph.py) proposes an edit. A two-second sleep fits its schema but fails when the update takes three seconds.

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

Add a fourth case to the three diagnoses. Try this sanitized input, then replace it with a short log from a recurring failure. Strip secrets, personal data and private URLs.

```json
{
  "job": "checkout-smoke",
  "log": "Setup stopped. Runner timed out before tests started."
}
```

**Before seeing an answer**, write down the expected action and the words that would justify it. For this control require `inspect_runner` and a literal quote showing a runner timeout before testing. Reject a claim that the checkout test failed.

- **Diagnosis only.** No Git access is needed. In a separate Personal installation [choose the client and check compatibility](./ci-run.md). Use the same `ci_decision` graph. Replace both parameters and use a fresh key for the new case. This sends the log to the agent, uses quota and can change the default. Compare both versions on the same inputs and [stop on regression](./improve.md).
- **Need a patch?** First reproduce a code failure. [Register a trusted project](./coding.md#register-a-personal-project), pin its commit and use a separate coding step. [Locate the patch](./coding.md#patch), check that it applies to that revision, inspect the diff and rerun the test independently. A runner timeout alone is no reason to change the test.

### Hand off an approved version

1. Personal history stays local. Send the reviewed commit and file path, `default/ci_decision`, the control input above and its acceptance criteria.
2. On Team, have the administrator check the worker and account. Pause automatic starts. An Editor records the previous default and publishes the approved unprotected graph. Add the **Team version ID** from the receipt to the handoff.
3. A colleague [signs in independently](./team.md), checks the namespace, version ID and input schema, then verifies the control. Viewer and Transcripts allow reading a saved answer. Starting a new run also requires Operator and uses team quota. Return the run ID, version and supporting quote. Stop on any mismatch.

[Follow the handoff commands](./examples.md#hand-off-the-decision-graph) with the additional runner control.

## Repeat the check offline

Example verified with Kora v0.1.3. [Download the v0.1.3 lesson files](https://github.com/realkarych/kora/archive/refs/tags/v0.1.3.zip). From the extracted root with the [development environment](https://github.com/realkarych/kora/blob/v0.1.3/design/verification.md#local-checks) prepared, use the recorded inputs. Run the commands separately. The sleep proposal fails with exit 1. The bounded wait passes with exit 0.

```sh
uv run --offline --no-sync python -I -B examples/flaky-test/check.py --params
uv run --offline --no-sync python -I -B examples/flaky-test/check.py < examples/flaky-test/sleep.json
uv run --offline --no-sync python -I -B examples/flaky-test/check.py < examples/flaky-test/wait.json
```
