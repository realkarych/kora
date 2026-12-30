# Route a checkout failure

`e2e-checkout` failed on `test_order_ready_banner`. Should an engineer request a fix, or just ask where to look next? For a Team start, use the [GitHub label adapter](github-label.md) with a pinned engineer, issue, failed attempt and repair version. A label requests a change. A different authorized reviewer decides whether to approve it. A direct CI signal only suggests a diagnosis.

For your own repository, use the [product settings](github-label.md#configure-your-product) with a reviewed graph, one Git path and your own checker. The [invoice test](../../tests/team_authorization/test_product_label.py) exercises two incidents with a temporary repository and simulated GitHub. The checkout job, banner assertion, fixed event schedule and public signing key below are tutorial fixtures.

## Try the routing offline

From a trusted checkout with the [development environment](../../design/verification.md#local-checks) installed, run the synthetic exercise.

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

This prints proposals only. No server, account, model, GitHub call, repair or persistent state is involved. Duplicate checks last one process. The Team adapter checks current GitHub state on every delivery and uses Kora’s existing receipt for replay. It never fetches upstream logs.

The [test](../../tests/cli/test_ci_intake.py) also deploys the actual graph in a disposable in-process service, pins its version and checks a recorded answer and replay. Expect `inspect_test` with `AssertionError: expected ready, got pending`. One failure cannot prove a race. If you reproduce it, wait for the order update with a timeout and keep the original assertion. A fixed `time.sleep(2)` fails when the update takes three seconds.

```sh
KORA_TEST_DATABASES=sqlite uv run --offline --no-sync pytest -q tests/cli/test_ci_intake.py
```

For a trusted local sender, [rehearse the Team webhook](team-webhook.md) through a diagnostic worker claim. The server selects the current default when it accepts the delivery.

## Prepare one manual Team start offline

This synthetic checkout exercise requires both `KORA_TEAM_REPAIR_LABEL` and `intake` to be absent. The [manual helper](label.py) cannot authorize a product webhook. The Operator first confirms that user 41 may request a fix for issue #17 and
that run 61, attempt 2 is still the linked failure. Keep [that record](confirmed.json)
separate from the event. Its delivery UUID and SHA-256 identify the exact body.
For a different checkout, use a private copy with the independently confirmed CI
`head_sha`. It must match the repair file's `base_commit`.

Try these synthetic pins from the checkout root, or use a file containing the
six-field JSON value of `KORA_TEAM_REPAIR`.

```sh
repair=$(mktemp)
cat > "$repair" <<'JSON'
{
  "graph_version": "gv_01J00000000000000000000000",
  "repo": "checkout",
  "path": "tests/test_checkout.py",
  "base_commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "check_sha256": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
  "check_socket": "/private/check.sock"
}
JSON
d=examples/ci-intake
uv run --offline --no-sync python -I -B "$d/label.py" "$repair" "$d/confirmed.json" \
  issues 8da91e5a-5069-4a09-8696-c959a29470e6 \
  sha256=b23b9c2bc7dd483f0953745337cf519a7fd208abe1ce03ab2c52b766cae40409 < "$d/github.json"
rm "$repair"
```

The final arguments represent `X-GitHub-Event`, `X-GitHub-Delivery` and
`X-Hub-Signature-256`. The public test key `kora-synthetic-only` signs the raw
bytes including the final LF. Anyone can sign this exercise. Never use it for live input.

Review the single output line before a manual Operator start. Use `key` as the
idempotency key and `body` as the request. A freshly confirmed relabel keeps
the same key for the same repair. Only [check.py](../flaky-test/check.py)
`--params` supplies model input. The script sends nothing, stores no events
and leaves repository and verifier checks to Team.
