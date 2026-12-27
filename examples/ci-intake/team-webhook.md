# Receive a trusted CI diagnosis on Team

A trusted sender on the Team server's loopback interface can submit two parameters to `default/ci_decision`. A remote CI runner cannot post directly. The binding selects a graph. **Kora pins its current default version and graph account revision at acceptance.** The sender cannot pin a version in advance. If you require a specific release, use the [explicit version trigger](../ci-decision/README.md#verify-as-a-colleague) instead.

## Rehearse offline first

From the checkout root with the [development environment](../../design/verification.md#local-checks) installed, run this [integration test](../../tests/team_authorization/test_ci_intake_webhook.py).

```sh
KORA_TEST_DATABASES=sqlite uv run --offline --no-sync pytest -q tests/team_authorization/test_ci_intake_webhook.py
```

It uses in-process Team routes, synthetic credentials and a registered test worker. It checks the signed delivery through the worker's `triage` claim. No network listener, provider call or external deployment is involved. It does not qualify TLS, a live worker or the origin of a CI failure.

## Check an existing installation

Use an OIDC-enabled [Team server](../../docs/src/content/docs/team-setup.md) with a local Codex worker and an enabled graph account. The primary origin must be `https://127.0.0.1` with the configured port. Both management and delivery require a peer address of `127.0.0.1` as seen by the server. A published container port alone does not establish this. Keep the listener private.

Check that the server has a private directory (`0700`) configured as [`KORA_TEAM_WEBHOOK_SECRETS`](../../docs/src/content/docs/webhooks.md#configure-the-team-server). In an authenticated Team shell with Viewer access and `KORA_URL` set to that primary origin, check the [reviewed release](../ci-decision/README.md#publish-as-editor) and any existing binding.

```sh
kora launchable-graphs ci_decision --namespace default --json
kora webhook show ci_decision checkout_ci --namespace default --json
```

Check the version ID and input schema against the release receipt and source. Pause an existing binding before changing the default. Confirm the new default before resuming. A catalog check alone cannot prevent a concurrent release.

Only for a new binding, the intended Operator with Viewer access runs the following command. Repeating `set` can change the initiating identity.

```sh
kora webhook set ci_decision checkout_ci --namespace default --json
```

Use the returned `binding_id` for the [key generation step](../../docs/src/content/docs/webhooks.md#create-a-binding-and-its-signing-key). Keep the unique key outside Git, the worker and PR jobs. The sender can initiate billable work on this binding. It receives no read access. Use only trusted synthetic inputs on a dedicated worker. Local tools can exercise the worker's filesystem and network privileges.

## Check the delivery

In the [Standard Webhooks sender](../../docs/src/content/docs/webhooks.md#send-a-signed-delivery-and-test-replay), replace the three assignments below in place. Sign the exact body and reuse the delivery ID for retries of this incident. Kora checks the signature and timestamp. The sender must establish the incident's origin and current state. Send no bearer token, cookies, issue text or raw event.

```python
url = "/api/v1/hooks/default/ci_decision/checkout_ci"
delivery = "checkout-61-2"
body = b'{"job":"e2e-checkout","log":"FAILED tests/test_checkout.py::test_order_ready_banner - AssertionError: expected ready, got pending"}'
```

Expect `201` with the run and version IDs. Retry with the same ID and parameters and a fresh signature for `200` and the original receipt. Changed parameters under that ID conflict (`409`). A signature over a timestamp more than five minutes old fails (`401`). An off-host request, a paused binding, lost Operator rights or a disabled graph account blocks delivery, including replay (`403`). Adding `graph_version` to this graph's inputs fails validation (`422`).

With Viewer and Transcripts, inspect the saved result by run ID. Check for `inspect_test` and a literal quote supporting the assertion failure. A receipt alone gives no diagnosis.

```sh
kora result "${RUN_ID:?Set the accepted run ID}" --namespace default --json
```
