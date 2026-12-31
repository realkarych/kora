# Publishing checked results

A publisher delivers a checked result to one installation-approved destination. The [publisher protocol](../src/kora/protocols/publisher.py) separates this authority from the Git reader, graph commands, worker credentials and event delivery. An incoming message cannot authorize a publication.

Personal graphs default to an [offline simulation](execution.md#personal-extensions). Its synthetic identifiers and `dry_run` receipt grant no live authority. Reads by intent digest return the saved receipt in either mode.

## Personal live publication

Set `KORA_PERSONAL_PUBLISHERS` on the Personal service to the path of a private JSON file. The [binding loader](../src/kora/plugins/publisher/live.py) requires a regular file owned by the service user, mode `0600`, with one link. Keep it outside workspaces. It accepts a `targets` array of up to 64 entries with unique target names. Each entry holds a `target` and `secret`. Use a fine-grained GitHub token or a signing key with an `app` containing `app_id`, `client_id` and `installation_id`. Telegram uses a bot token. The service owns the credentials for the lifetime of the bindings. Graphs supply logical names only.

Use `mode="live"` and a target with `personal_direct=true` and `require_approval=false`. A missing binding fails explicitly. Live GitLab and Confluence requests fail with `unsupported_live_provider`.

- `github:reviews` requires a nonempty `change` VcsRef. Every supplied verification result must pass without a timeout, exit with zero and match the repository, base, change and patch digest. Kora applies the stored patch to the pinned base in a private Git index, checks the commit and publishes a draft only. The user's checkout stays untouched.
- `github_issue:tracker` takes `title`, `body` and optional `labels` and `dedup_key`. Static options take precedence. Kora checks up to 16 allowed labels on GitHub before creation. It never creates a label.
- `telegram:alerts` takes UTF-8 `text` within the target's byte limit. A lost response leaves delivery uncertain.

The [worker](../src/kora/standalone/personal_worker.py) runs the publisher after sealing the attempt and starting heartbeat supervision. The [store](../src/kora/engine/publication_store.py) reserves the action and deduplication key under the active claim before any network request. Each write runs outside the database transaction. Recovered reservations allow read-only reconciliation. A branch alone never authorizes a new PR on recovery.

Set `notify_inbox=True` to keep a [Personal Inbox](interfaces.md#personal-inbox) receipt for a confirmed publication or reuse. For a newly confirmed issue, `notify_mentions` queues one separate comment for up to eight installation-allowed logins. The outbox checks the comment marker before posting and retries independently of publication. A confirmed comment establishes that GitHub accepted the mentions. Kora cannot observe a recipient's notification settings or delivery to their device.

## Choosing a destination

| Destination | Fixed by the installation | Decision | Recovery after a lost create response |
| --- | --- | --- | --- |
| GitHub or GitLab | Owner and repository, repository ID, publisher account, base branch, draft only | Independent commit-bound Inbox review | Read complete history for the reserved branch and checked head |
| Confluence | Atlassian site, space and parent page | Inbox review of the checked summary | Read the page carrying the exact intent marker |
| Telegram | Numeric chat ID and an explicit 1–4,096 byte ceiling | Inbox review by default | Stop with an unknown outcome |

Only a Telegram summary can have both `require_approval=false` and `informational_no_approval=true`. An administrator must set both. A graph cannot set these flags. The exception covers the validated `StructuredOutput` summary of the granted agent step. Session artifacts, arbitrary files, commands and changes to code or documents are outside this grant.

## Installation and preflight

1. Discover a `publisher.<provider>` entry through the [provider registry](../src/kora/protocols/loading.py). Its metadata identifies a versioned adapter factory with a closed object schema. Discovery grants no rights.
2. Give the installation a `Binding` for a logical name such as `confluence:reports`. A `Grant` pins the namespace, graph, graph version, top-level step and name. An absent or ambiguous binding, a different provider or an ungranted name fails preflight. Keep service credentials inside the privileged process. A factory receives a detached intent and checked bytes after reservation.
3. Attach a [publication plan](../src/kora/engine/custom_publishers.py) to the trusted Team composition for a registered version. The plan pins its deployment digest and supplies a read-only loader for the checked result of a specific run and node. The embedded Team service accepts the plan before worker registration. There is one optional plan per execution profile. The existing preflight and deployment handlers check a matching pinned submission. Start acceptance rechecks the active version, catalog and graph account before creating a run. Replay of a start receipt creates no work.
4. For a reviewed service result, use the existing Inbox step with the question `Publish to confluence:reports?`. The service expands the name into the exact site, space and parent in the question before computing the review revision. The [Team test](../tests/team_authorization/test_custom_publication.py) demonstrates registration, plan binding, a real Inbox response and the resulting page receipt.

The extension point is programmatic. It uses existing graph and Inbox contracts. The Team service keeps its credentials separate from Personal bindings. The [reference adapters](../src/kora/plugins/publisher/offline.py) simulate all four services in memory. A simulation never contacts the host named in a receipt. The opt-in [GitHub repair publisher](architecture.md#publishing-an-approved-repair) retains its private socket, bounded frames, nonce checks, scoped grants and one-file policy.

## What the reviewer approves

For code the trusted checker opens a commit-bound request with `code_review_form`, the actual diff and verification result. The gates include `publication.artifact` for the diff and `verification` for the check output. The candidate branch is `kora/review/<run ID>`. The checked commit must be the direct child of the pinned base. The publisher may create that branch once. It cannot update an existing branch, delete one, merge or create a ready request. The independent reviewer must differ from the run initiator and candidate. The legacy draft dispatcher cannot consume this approval.

For services the [authority check](../src/kora/engine/publication_authority.py) requires the exact approved Inbox revision, context artifact, result digest, schema and source checks. It verifies the stored artifact is present and valid, checks its size and hashes the supplied bytes again. The actor must be a user with current Viewer, transcript and approval rights. Both paths check the graph account revision for the run and the installation grant. Code requires an active run. A service may also consume the final scheduling mark of a successful run because ordinary Inbox approval settles the graph in the decision transaction. Cancellation, failure and expiry do not grant delivery.

If the publisher sees a pending step and the run succeeds before maintenance acquires the run lock, maintenance leaves the scheduling mark in place. The next scheduler pass checks the approved result before retiring the mark.

## Durable dispatch and operator recovery

The intent digest is SHA-256 of canonical UTF-8 JSON. It includes the run and node, grant, destination including action kind and constraints, approval ID and revision when required, artifact version and digest, check digests, and the base and head for code. Changing any binding invalidates the reservation.

The [shared dispatcher](../src/kora/engine/custom_publishers.py) and [repair integration](../src/kora/engine/repair_dispatch.py) commit the reservation under the run lock, check the stop signal and deadline before commit, release the transaction, then perform one operation. They reacquire the lock and compare the saved reservation before recording a response. The repair pilot keeps its existing observation format. Other publishers store one bounded observation on a resolved `publication` wait keyed by node instance. The approval remains unchanged.

| Durable stage | Next permitted operation |
| --- | --- |
| No reservation | Reserve `publishing` for VCS or `creating` for a service |
| `publishing` | Wait one minute for the owner. An abandoned ref write closes as unknown |
| `published` | Recheck authority and reserve creation of one draft |
| `creating` | Wait one minute for an outstanding call. After abandonment only lookup is allowed |
| `lookup` | Read history without writing |
| `closed` | None |

A lost reply never authorizes a second write. An open reservation can still be reconciled after approval expiry, revocation of write access, cancellation or failure of the run. Read-only lookup checks the configured destination, intent digest and artifact bytes. A confirmed branch alone (`published`) still requires current write authority to create a draft request.

A confirmed lookup requires exactly one open draft at the checked head with the right destination, or one Confluence page with the intent marker and matching contents. Missing, conflicting, paginated or unavailable history leaves the result unknown. Telegram cannot prove delivery by lookup. Inspect the destination manually on an unknown outcome. Restarting Kora or reusing a start key cannot resend it.

[Actions](interfaces.md#inspect-external-actions) returns bounded identifiers, digests, status, time and validated links. Each link must match the configured host, resource and returned number exactly. Telegram has no link. No payloads, review comments, tokens, headers or raw provider errors appear in these receipts.

## Personal GitHub deduplication

Use a static `dedup_key` or an input path such as `inputs.data.key`. The namespace, graph and destination scope the key across runs and graph versions. On a verified match, `on_existing="reuse"` returns the existing reference, `"skip"` records a skipped action and `"fail"` refuses publication. A local match requires confirmation from GitHub. An unresolved reservation blocks another creation. The [issue adapter](../src/kora/plugins/publisher/github_issue.py) checks up to ten pages of 100 repository issues and pull requests within the transport limits. It skips pull requests and requires a unique match from the configured account. Ambiguous markers, malformed pagination or incomplete history leave the outcome unknown and prevent creation. A same-run match must retain the title, body and labels. A prior run can have different labels if its intent and deduplication markers are intact.

The [draft adapter](../src/kora/plugins/publisher/github_pr.py) checks the reserved branch, repositories, base branch, opener and key marker on a single open draft. Only an explicit cross-run lookup can report a different commit. A deduplicated receipt keeps the current candidate in `bound_commit_sha` and the existing draft's head in `observed_head_sha`. Creation and ordinary readback still require the checked head.

## Offline verification

Run the following with both database fixtures available.

```sh
KORA_TEST_DATABASES=sqlite,postgresql uv run --no-sync pytest \
  tests/engine/test_custom_publishers.py tests/api/test_custom_publisher_actions.py \
  tests/team_authorization/test_custom_publication.py tests/team_authorization/test_team_preflight.py \
  tests/team_authorization/test_repair_publication.py tests/team_authorization/test_local_repair.py \
  tests/standalone/test_repair_publisher.py tests/standalone/test_repair_check.py \
  tests/cli/test_flaky_publisher.py tests/cli/test_flaky_publisher_app.py tests/cli/test_outcome_actions.py \
  tests/api/test_action_status.py tests/architecture/test_import_layers.py
```
