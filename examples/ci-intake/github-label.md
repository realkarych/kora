# Start one verified repair from a GitHub label

An administrator links one engineer, one open issue and one failed Actions attempt to a Team binding. When that engineer adds `kora-fix`, a trusted ingress runs [github_label.py](github_label.py) once. A successful delivery can start billable work. The engineer's label authorizes a repair request only. Review, approval and any publication remain separate.

## Rehearse locally

From the trusted checkout with the development environment and the `github-app` extra installed, run the [adapter tests](../../tests/cli/test_github_label.py).

```sh
KORA_TEST_DATABASES=sqlite uv run --offline --no-sync pytest -q tests/cli/test_github_label.py tests/team_authorization/test_label_admission.py tests/team_authorization/test_checkout_factory.py tests/team_authorization/test_product_label.py
```

Tests use ephemeral keys, HTTPS on loopback and in-process ASGI. The CLI has no test flag or GitHub origin override. The abbreviated [offline event](github.json) lacks the full repository name, sender login and label ID required here.

The [invoice test](../../tests/team_authorization/test_product_label.py) compiles a different graph and uses two issues and two commits in a temporary Git repository. A checker on a private Unix socket verifies a 30-day payment term. Check that an invalid proposal creates no review, a reviewer can reject a verified change, the requester cannot decide, and the next issue can reach approval. Each retry returns its original receipt. The test simulates worker and GitHub responses. It needs no live model, Docker daemon, GitHub write or external deployment.

The [checkout test](../../tests/team_authorization/test_checkout_factory.py) sends a signed label twice with different GitHub delivery IDs to Team. It checks one run, a 403 for self-approval and no publisher calls before a different reviewer approves. The simulated GitHub App then records one branch and one draft at the reviewed SHA. Only the test supplies Team's clock for the Standard Webhooks timestamp. The CLI uses system time.

## Bind the incident

1. Use an isolated service account on the Team host and a protected copy of this checkout. Keep agents, PR jobs and the publisher out of its files and environment. Register a **separate GitHub App** with only Metadata, Actions and Issues read access. Subscribe to [Issues](https://docs.github.com/en/webhooks/webhook-events-and-payloads#issues) as JSON. Install on just the selected repository. The administrator controls that installation. The adapter checks the App and installation permissions, [requests a token for one numeric repository ID](https://docs.github.com/en/rest/apps/apps#create-an-installation-access-token-for-an-app) and verifies the token's visible repositories.
2. Prepare [Team commit reviews and a verified local change](../../design/architecture.md#preparing-a-verified-local-change). Publish the reviewed graph for the Docker Codex worker. Use a dedicated writable bare copy of the selected repository with the exact failed commit. Independently verify the copy against the GitHub repository ID. Choose one regular text file and run your trusted checker under the Team server account. Skip the manual start.
3. Enable [Team webhooks](../../docs/src/content/docs/webhooks.md#configure-the-team-server) on the primary HTTPS listener at `127.0.0.1`. Both the CLI and adapter must connect from `127.0.0.1` as seen by Team. Confirm that the Docker Codex worker is registered and the graph account is enabled. Keep the ingress off and the signing key absent during initial setup.

The commands below use the invoice example. Substitute your own graph, trigger name and namespace. For the checkout tutorial use `review_checkout_repair checkout_issue --namespace default`. In the intended Operator's authenticated shell with Viewer access, inspect the current session and binding. Record the session's `owner` as `owner_id`. The binding view does not expose its owner.

```sh
kora session --json
kora webhook show repair_invoice_terms billing_policy --namespace default --json
```

For a new binding, create it and record `items[0].binding_id`. Repeating `set` on an existing binding can replace its owner. Pause before reconfiguration and confirm ownership independently.

```sh
kora webhook set repair_invoice_terms billing_policy --namespace default --json
kora webhook pause repair_invoice_terms billing_policy --namespace default --json
```

Give Team and the adapter identical administrator-controlled values for `KORA_TEAM_REPAIR` and `KORA_TEAM_REPAIR_LABEL`. The following record is `KORA_TEAM_REPAIR_LABEL`. Independently confirm that the GitHub sender ID belongs to the person who owns the binding. Record the issue's numeric ID and number separately. Verify its association with the failed run and attempt. Replace all sample values.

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

## Configure your product

Set `KORA_TEAM_REVIEW_REPOSITORIES` on Team, for example `{"billing":"/srv/kora/accounts.git"}`. Use the logical name `billing` in `KORA_TEAM_REPAIR`. The GitHub repository name can differ. In this example the administrator has verified that `fixture/accounts` has ID 31. Replace the example values with your reviewed graph version, the failed 40-character commit SHA, the socket path and the SHA-256 of your checker and its inputs.

```json
{
  "graph_version": "gv_01J00000000000000000000000",
  "repo": "billing",
  "base_commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "path": "policies/invoice.json",
  "check_socket": "/srv/kora/checks/invoice.sock",
  "check_sha256": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
  "intake": {
    "kind": "product",
    "binding_id": "01J00000000000000000000001",
    "repository_id": 31,
    "repo": "billing",
    "path": "policies/invoice.json",
    "check_sha256": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
  }
}
```

Both processes check that `intake` matches the label's binding and numeric repository ID and the approved repository key, literal path and checker digest. Team reads the Git blob at the pinned base and requires the [checker protocol](../../src/kora/standalone/repair_check.py) to reproduce the failure before starting. After one tool-free structured proposal, it checks the original again and requires verified replacement text for that file before opening Inbox. The [checkout verifier](../flaky-test/VERIFIER.md) demonstrates the protocol with a fixed banner race. Supply a checker that tests your own failure and rejects unrelated edits.

For the adapter, use a private directory outside Git with an absolute canonical path, mode `0700` and no symlinks. Each file must be owned by the adapter user, private (`0600`), regular, unlinked elsewhere and at most 4096 bytes. The following `settings.json` selects the existing `default/repair_invoice_terms/billing_policy` binding. The port belongs to the primary Team HTTPS listener.

```json
{
  "owner": "fixture",
  "repository": "accounts",
  "app_id": 11,
  "client_id": "fixture-app",
  "installation_id": 21,
  "port": 8480,
  "product": {
    "namespace": "default",
    "graph": "repair_invoice_terms",
    "trigger_name": "billing_policy",
    "job": "invoice-policy",
    "params": {"required_days": 30}
  }
}
```

Set `job` to the exact Actions job name. Supply a JSON object in `params` matching the deployed graph's input schema. Use only reviewed local values safe for the model and run history. Keep secrets out of these parameters. The adapter refuses a missing or extra `product` block relative to `intake`. A URL cannot replace the three route names.

**Checkout tutorial only.** Omit both `intake` and `product`. Use the [six checkout fields](README.md#prepare-one-manual-team-start-offline) and the [checkout graph and checker](../flaky-test/VERIFIER.md#prepare-a-commit-for-inbox). This selects `checkout`, `tests/test_checkout.py`, `e2e-checkout`, the [local example inputs](label.py) and `default/review_checkout_repair/checkout_issue`. The original `settings.json` remains valid.

```json
{"owner":"fixture","repository":"checkout","app_id":11,"client_id":"fixture-app","installation_id":21,"port":8480}
```

## Enable delivery

Add the remaining private files to the adapter directory.

| File | Contents |
| --- | --- |
| `GITHUB_WEBHOOK` | Dedicated GitHub webhook secret, at least 32 random bytes encoded as text. Use that exact text at GitHub. |
| `GITHUB_KEY` | Read-only App's RSA private key in PEM format |
| `TEAM_CA` | Private CA certificate in PEM format for the Team listener at `127.0.0.1` |
| `WEBHOOK_<binding_id>` | Private copy of the binding's unique [Standard Webhooks key](../../docs/src/content/docs/webhooks.md#create-a-binding-and-its-signing-key) including `whsec_` |

Restart Team with those settings. Confirm the worker registration and version again. An optional publisher must target the same numeric repository ID. The server checks the owner and delivery ID, selects the pinned version and refuses manual starts of that version. Resume only after the adapter and server agree.

```sh
kora webhook resume repair_invoice_terms billing_policy --namespace default --json
```

## Call from the ingress

Use a fixed executable and directory. Supply only `KORA_TEAM_REPAIR`, `KORA_TEAM_REPAIR_LABEL` and the following three header values in the child environment. Reject duplicate headers and non-JSON or encoded bodies at ingress. Pipe the exact request bytes to stdin, at most 256 KiB, then close it. Do not log bodies, signatures, tokens or keys.

| Header | Child variable |
| --- | --- |
| `X-GitHub-Event` | `HTTP_X_GITHUB_EVENT` |
| `X-GitHub-Delivery` | `HTTP_X_GITHUB_DELIVERY` |
| `X-Hub-Signature-256` | `HTTP_X_HUB_SIGNATURE_256` |

```sh
/opt/kora/.venv/bin/python -I -B /opt/kora/examples/ci-intake/github_label.py /srv/kora-label
```

The adapter [verifies the raw HMAC](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries) and event pins before any request. The ingress owns delivery scheduling and timeouts. Allow up to 25 seconds for outbound checks and delivery after input closes. GitHub signs the body only. A UUID supplies no freshness guarantee.

At `api.github.com`, the [current run](https://docs.github.com/en/rest/actions/workflow-runs#get-a-workflow-run) must still be the pinned failed attempt on the same repository and base. Its [attempt-specific jobs](https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run-attempt) must fit one page of 100 with exactly one match for the configured job name. That job must be a completed failure on the same run and commit. The [issue](https://docs.github.com/en/rest/issues/issues#get-an-issue) must still be open, carry the same label ID and name, and lack a PR marker. The [current collaborator](https://docs.github.com/en/rest/collaborators/collaborators#get-repository-permissions-for-a-user) must match the sender's ID, login and User type with base permission `write` or `admin`. If GitHub also returns `user.permissions`, `push` must be true. These observations can change after the checks.

Only the local parameter object goes to `POST https://127.0.0.1:<port>/api/v1/hooks/<namespace>/<graph>/<trigger_name>`. No GitHub issue text or CI log is forwarded. The sender uses the private CA, ignores proxies and follows no redirects. Expect an accepted JSON receipt on stdout for HTTP 201 or 200 with the pinned graph version. A receipt confirms acceptance only.

A different authorized reviewer opens **Commit reviews** and checks the GitHub sender ID, issue, run and attempt alongside the local commit, diff and reports. Inspect the destination before approving. A local commit proves no GitHub action.

## Retry or move to the next incident

On failure, check Team history before redelivery. A lost response or version mismatch may follow a successful start. Reapplying the label repeats GitHub checks and signs the same Team delivery ID with a fresh timestamp. The ID is `repair-` plus the SHA-256 hex digest of canonical JSON containing `repair` (the key for version, repo, base, path and checker digest) and `label` (the eight fields). Keep the same pins and parameters on retry. Team returns the original receipt even after rejection or completion. Changing parameters under that ID conflicts. A retry cannot request a second proposal.

One Team process admits one configured incident at a time. For a new issue or failed attempt, an administrator must update both processes.

1. Stop ingress, wait for active deliveries and pause the webhook. Let accepted runs, reviews and any publication finish before switching.
2. Confirm the new issue ID and number, sender, run ID, attempt and failed SHA. Check the new base exists in the dedicated copy. Update the label and repair pins together. Recheck the product settings and checker. A changed base, file or checker requires a fresh repair configuration. The same webhook binding can serve the same graph and Operator. Repeating `set` can change the owner.
3. Restart Team with the new pins, verify the worker and binding, then resume delivery and ingress. Expect a new delivery ID. Discard stale queued events. The GitHub body alone cannot distinguish two failed attempts for the same issue.

Pause the invoice binding before changing the pins.

```sh
kora webhook pause repair_invoice_terms billing_policy --namespace default --json
```

Resume the same binding after reconfiguration and verification.

```sh
kora webhook resume repair_invoice_terms billing_policy --namespace default --json
```

To return to manual admission, keep ingress stopped and the binding paused, drain accepted work, remove the adapter's signing key, unset `KORA_TEAM_REPAIR_LABEL` and remove `intake` from `KORA_TEAM_REPAIR` before restarting Team. To disable repair entirely, also remove the repair and publisher settings.
