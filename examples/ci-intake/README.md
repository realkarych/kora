# Route a checkout failure offline

`e2e-checkout` failed on `test_order_ready_banner`. Should an engineer request a fix, or just ask where to look next? From a trusted checkout with the [development environment](../../design/verification.md#local-checks) installed, run the synthetic exercise.

```sh
uv run --offline --no-sync python -I -B examples/ci-intake/rehearse.py
```

| Input | What to check in the output |
| --- | --- |
| [GitHub Issues](github.json) | An engineer opens synthetic issue `#17` and links CI run 61, attempt 2. Only when an authorized engineer adds `kora-fix` should `label` show `propose_request`. The title and body never become instructions, parameters or output. |
| Repeated delivery or label | `replay` for the same delivery, `conflict` for changed content under that ID, `already_requested` for a fresh label on the same repository and issue. |
| [Direct CI signal](ci.json) | Only `direct_ci` proposes [ci_decision](../ci-decision/README.md). The exercise ignores `requested_action` and checks only the recorded `job` and `log` against the compiled graph. |

**Try a refusal.** In a scratch copy, change the GitHub sender ID to `42` or remove the label. Expect `reject` for the issue and unchanged diagnostics. Change the CI attempt to `1` and the direct signal is rejected too.

Both files are untrusted excerpts. The [exercise](rehearse.py) supplies the channel and delivery IDs separately. `CurrentIssue` and `FailedJob` stand in for independent checks of the app installation, allowed repository, engineer and current permission, open issue and label, linked failure, commit and sanitized excerpt. The direct signal cannot change those records.

This prints proposals only. No server, account, model, GitHub call, repair or persistent state is involved. Duplicate checks last one process. A live integration would still need authenticated deliveries, fresh source checks, safe log collection, durable acceptance and recovery, and separate approval before publication.

The [test](../../tests/cli/test_ci_intake.py) also deploys the actual graph in a disposable in-process service, pins its version and checks a recorded answer and replay. Expect `inspect_test` with `AssertionError: expected ready, got pending`. One failure cannot prove a race. If you reproduce it, wait for the order update with a timeout and keep the original assertion. A fixed `time.sleep(2)` fails when the update takes three seconds.

```sh
KORA_TEST_DATABASES=sqlite uv run --offline --no-sync pytest -q tests/cli/test_ci_intake.py
```

For a trusted local sender, [rehearse the Team webhook](team-webhook.md) through a diagnostic worker claim. The server selects the current default when it accepts the delivery.
