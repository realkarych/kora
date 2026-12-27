---
title: "Where should you look next?"
description: "Read a recorded answer, run the graph with Codex on an Apple silicon Mac or open an existing team deployment."
sidebar: { label: "Run and read the result", attrs: { data-lesson: "2" } }
hero:
  tagline: "Give the graph a job name and a short log. Look for a recommendation and the words that support it."
---

<div data-choices="Choose a way to follow along">
<div data-option="Recorded answer">

Use the sample below to finish the tutorial on any device. You can skip setup and keep your model quota.

</div>
<div data-option="Mac with Codex">

On an Apple silicon Mac, [set up Codex and the personal service](./install.md#set-up-personal-runs-on-apple-silicon). Open the folder with [graph.py](./index.md). Use a separate personal installation with no Team connection variables set.

**A live run uses subscription quota.** Kora publishes a new version as the default even if the run fails to start. The personal agent receives the sample log and can run commands and access the web with your permissions. Use only trusted files and synthetic data.

<div class="modes" data-choices="How to follow along">
<div data-option="On your own">

Check the file and run the command once when ready.

</div>
<div data-option="With an agent">

<pre data-copy data-task>Read graph.py and check that it defines ci_decision with one Codex step. Review the command I paste next. Show what goes to the model and which default changes. Wait for my explicit confirmation before running it. Return the run ID and output.</pre>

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

Keep `run_id` and `graph_version_id`. Replace `run_ID` in `kora open run_ID` to open the saved run in the [console](./console.md). Lost the response? Repeat the command with the same file, inputs and key to recover an accepted run. Use a fresh key only for new work.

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
