---
title: "Where should you look next?"
description: "Read a recorded CI diagnosis, run it on macOS or Linux, or check a published Team version."
sidebar: { label: "Run and read the result", attrs: { data-lesson: "2" } }
hero:
  tagline: "Give the graph a job name and a short log. Look for a recommendation and the words that support it."
---

<div data-choices="Choose a way to follow along">
<div data-option="Recorded answer">

Use the sample below to finish the tutorial on any device. You can skip setup and keep your model quota.

</div>
<div data-option="Personal · macOS / Linux">

Open [graph.py from lesson 1](./ci-tutorial.md) in a separate Personal profile without Team connection variables. [Set up your client](./install.md#client), sign in and match the file to it. The download uses `Harness.CODEX`. For Claude Code or Pi change a copy to `Harness.CLAUDE` or `Harness.PI`.

Run `kora compile graph.py --format json` again. Then check `kora preflight graph.py --json` against that service. Look for `installation.valid=true` and inspect permissions and worker evidence. [Preflight](./releases.md#check-before-publishing) neither publishes the graph nor checks your model login.

**A live run uses subscription quota.** Kora publishes a new version as the default even if the run fails to start. The agent receives the job and log and can run commands and access the web with your permissions. Use only trusted files and synthetic data.

<div class="modes" data-choices="How to follow along">
<div data-option="On your own">

Check the file and run the command once when ready.

</div>
<div data-option="With an agent">

<pre data-copy data-task>Read graph.py and check that it defines ci_decision with one triage step using my chosen client. Review the command I paste next. Show what goes to the model and which default changes. Wait for my explicit confirmation before running it. Return the run ID and output.</pre>

Copy the command into the same chat for review.

</div>
</div>

```sh frame="none"
kora run graph.py \
  --idempotency-key flaky-checkout-001 \
  --param 'job="e2e-checkout"' \
  --param 'log="FAILED tests/test_checkout.py::test_order_ready_banner - AssertionError: expected ready, got pending"' \
  --json
```

Keep `run_id` and `graph_version_id`. Use `kora open run_ID` with your ID to inspect the [console](./console.md#find-runs-with-filters). [Lost the response?](./runs.md#lost) Check `kora runs` first. Replay only with the same key, version and inputs. An accepted request returns the saved run. Use a new key for new work.

</div>
<div data-option="Team server">

[Sign in to your team](./team.md). Ask for Viewer, Operator and Transcripts in the graph’s namespace. Confirm with the owner that a Codex worker is ready and the graph account is enabled.

In **Graphs**, open `ci_decision`. Check the team version ID and input schema against the approved release. If either differs or the graph is missing, use the recorded answer and check with your editor.

Enter these sample values for `job` and `log`. Select **Start run** only if you intend to send them to the model and spend team quota.

```json
{
  "job": "e2e-checkout",
  "log": "FAILED tests/test_checkout.py::test_order_ready_banner - AssertionError: expected ready, got pending"
}
```

In **Runs**, check the version ID and open the result.

</div>
</div>

## Recorded output for e2e-checkout

```json
{
  "next_action": "inspect_test",
  "quote": "AssertionError: expected ready, got pending"
}
```

In a real run, look for `node_path` equal to `triage` and read `output`. Here `inspect_test` tells us to check the test first. Your agent may quote a different part of the log. [Does it support the choice?](./ci-check.md)

If you [assess this saved answer](./compare.md#assess-a-saved-run) in v0.1.3, the full quote passes the check. Kora filters what it can send to the optional judge. For this quote, a request with `judge=true` can return `insufficient_evidence` before the judge runs. Keep the original quote and check it against the log yourself.

[Wrong answer](./runs.md#wrong) · [No response](./runs.md#lost) · [403 API005](./troubleshoot.md#access)
