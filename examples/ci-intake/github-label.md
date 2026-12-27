# Start one checkout repair from a GitHub label

An administrator links one engineer, one open issue and one failed Actions attempt to a Team binding. When that engineer adds `kora-fix`, a trusted ingress runs [github_label.py](github_label.py) once. A successful delivery can start billable work. The engineer's label authorizes a repair request only. Review, approval and any publication remain separate.

## Rehearse locally

From the trusted checkout with the development environment and the `github-app` extra installed, run the [adapter tests](../../tests/cli/test_github_label.py).

```sh
KORA_TEST_DATABASES=sqlite uv run --offline --no-sync pytest -q tests/cli/test_github_label.py tests/team_authorization/test_label_admission.py tests/team_authorization/test_checkout_factory.py
```

Tests use ephemeral keys, HTTPS on loopback and in-process ASGI. The CLI has no test flag or GitHub origin override. The abbreviated [offline event](github.json) lacks the full repository name, sender login and label ID required here.

The [end-to-end test](../../tests/team_authorization/test_checkout_factory.py) sends a signed label twice with different GitHub delivery IDs to Team. It checks one run, a 403 for self-approval and no publisher calls before a different reviewer approves. The simulated GitHub App then records one branch and one draft at the reviewed SHA. Only the test supplies Team's clock for the Standard Webhooks timestamp. The CLI uses system time.

## Bind the incident

1. Use an isolated service account on the Team host and a protected copy of this checkout. Keep agents, PR jobs and the publisher out of its files and environment. Register a **separate GitHub App** with only Metadata, Actions and Issues read access. Subscribe to [Issues](https://docs.github.com/en/webhooks/webhook-events-and-payloads#issues) as JSON. Install on just the selected repository. The administrator controls that installation. The adapter checks the App and installation permissions, [requests a token for one numeric repository ID](https://docs.github.com/en/rest/apps/apps#create-an-installation-access-token-for-an-app) and verifies the token's visible repositories.
2. Follow the [Team repair setup](../flaky-test/VERIFIER.md#prepare-a-commit-for-inbox) through graph publication and repair configuration. For a real incident, supply a dedicated bare copy containing the exact failed commit in place of the synthetic Git history. Check that its `tests/test_checkout.py` matches the verifier baseline. Use the logical name `checkout`. Leave the manual start step out.
3. Enable [Team webhooks](../../docs/src/content/docs/webhooks.md#configure-the-team-server) on the primary HTTPS listener at `127.0.0.1`. Both the CLI and adapter must connect from `127.0.0.1` as seen by Team. Confirm that the Docker Codex worker is registered and the graph account is enabled. Keep the ingress off and the signing key absent during initial setup.

In the intended Operator's authenticated shell with Viewer access, inspect the current session and binding. Record the session's `owner` as `owner_id`. The binding view does not expose its owner.

```sh
kora session --json
kora webhook show review_checkout_repair checkout_issue --namespace default --json
```

For a new binding, create it and record `items[0].binding_id`. Repeating `set` on an existing binding can replace its owner. Pause before reconfiguration and confirm ownership independently.

```sh
kora webhook set review_checkout_repair checkout_issue --namespace default --json
kora webhook pause review_checkout_repair checkout_issue --namespace default --json
```

Give both processes identical administrator-controlled JSON values for `KORA_TEAM_REPAIR` (the [six repair fields](README.md#prepare-one-manual-team-start-offline), with the reviewed version, check and 40-character base SHA) and `KORA_TEAM_REPAIR_LABEL`. Independently confirm that the GitHub sender ID belongs to the person who owns the binding. Record the issue's numeric ID and number separately. Verify its association with the failed run and attempt. Replace all sample values.

```json
{
  "binding_id": "01J00000000000000000000001",
  "owner_id": "01J00000000000000000000002",
  "repository_id": 31,
  "issue_id": 51,
  "issue_number": 17,
  "sender_id": 41,
  "run_id": 61,
  "attempt": 2
}
```

Use a private directory outside Git with an absolute canonical path, mode `0700` and no symlinks. Each file must be owned by the adapter user, private (`0600`), regular, unlinked elsewhere and at most 4096 bytes. Put only the following settings in `settings.json`. The port belongs to the primary Team HTTPS listener.

```json
{"owner":"fixture","repository":"checkout","app_id":11,"client_id":"fixture-app","installation_id":21,"port":8480}
```

| File | Contents |
| --- | --- |
| `GITHUB_WEBHOOK` | Dedicated GitHub webhook secret, at least 32 random bytes encoded as text. Use that exact text at GitHub. |
| `GITHUB_KEY` | Read-only App's RSA private key in PEM format |
| `TEAM_CA` | Private CA certificate in PEM format for the Team listener at `127.0.0.1` |
| `WEBHOOK_<binding_id>` | Private copy of the binding's unique [Standard Webhooks key](../../docs/src/content/docs/webhooks.md#create-a-binding-and-its-signing-key) including `whsec_` |

Restart Team with those settings. Confirm the worker registration and version again. An optional publisher must target the same numeric repository ID. The server checks the owner and delivery ID, selects the pinned version and refuses manual starts of that version. Resume only after the adapter and server agree.

```sh
kora webhook resume review_checkout_repair checkout_issue --namespace default --json
```

## Call from the ingress

Use a fixed executable and directory. Supply only the two settings above and the following three header values in the child environment. Reject duplicate headers and non-JSON or encoded bodies at ingress. Pipe the exact request bytes to stdin, at most 256 KiB, then close it. Do not log bodies, signatures, tokens or keys.

| Header | Child variable |
| --- | --- |
| `X-GitHub-Event` | `HTTP_X_GITHUB_EVENT` |
| `X-GitHub-Delivery` | `HTTP_X_GITHUB_DELIVERY` |
| `X-Hub-Signature-256` | `HTTP_X_HUB_SIGNATURE_256` |

```sh
/opt/kora/.venv/bin/python -I -B /opt/kora/examples/ci-intake/github_label.py /srv/kora-label
```

The adapter [verifies the raw HMAC](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries) and event pins before any request. The ingress owns delivery scheduling and timeouts. Allow up to 25 seconds for outbound checks and delivery after input closes. GitHub signs the body only. A UUID supplies no freshness guarantee.

At `api.github.com`, the [current run](https://docs.github.com/en/rest/actions/workflow-runs#get-a-workflow-run) must still be the pinned failed attempt on the same repository and base. Its [attempt-specific jobs](https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run-attempt) must fit one page of 100 with exactly one failed `e2e-checkout`. The [issue](https://docs.github.com/en/rest/issues/issues#get-an-issue) must still be open, carry the same label ID and name, and lack a PR marker. The [current collaborator](https://docs.github.com/en/rest/collaborators/collaborators#get-repository-permissions-for-a-user) must match the sender's ID, login and User type with base permission `write` or `admin`. If GitHub also returns `user.permissions`, `push` must be true. These observations can change after the checks.

Only [local parameters](label.py) go to `POST https://127.0.0.1:<port>/api/v1/hooks/default/review_checkout_repair/checkout_issue`. No GitHub issue text or CI log is forwarded. The sender uses the private CA, ignores proxies and follows no redirects. Expect an accepted JSON receipt on stdout for HTTP 201 or 200 with the pinned graph version. A receipt confirms acceptance only.

A different authorized reviewer opens **Commit reviews** and checks the GitHub sender ID, issue, run and attempt alongside the local commit, diff and reports. Inspect the destination before approving. A local commit proves no GitHub action.

On failure, check Team history before redelivery. A lost response or version mismatch may follow a successful start. Replaying the same incident or reapplying the label repeats all checks and signs the same delivery ID with a fresh timestamp. The ID is `repair-` plus the SHA-256 hex digest of canonical JSON containing `repair` (the repair key) and `label` (the eight fields). Team owns deduplication. Changing pins can produce a new start. Stop ingress and pause the binding before rollback. Let accepted work and reviews finish. Remove the adapter’s binding key, unset `KORA_TEAM_REPAIR_LABEL` and restart Team to return to manual admission. Keep the webhook paused.

```sh
kora webhook pause review_checkout_repair checkout_issue --namespace default --json
```
