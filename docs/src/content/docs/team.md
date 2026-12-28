---
title: "Use a team Kora instance"
description: "Sign in, create a CLI or MCP token, run a published graph with the local Team worker, and review results in Inbox."
sidebar: { label: "Team use" }
---

Use this guide if your team already runs Kora over HTTPS with OIDC sign-in. To start the bundled server and worker, follow [Self-hosted team setup](./team-setup.md).

## <span id="sign-in-and-request-namespace-roles"></span>How to join a team and request roles

Open your team's HTTPS console URL and choose **Sign in with OIDC**. After sign-in, **Your session** lists every namespace where you have **Viewer** access and shows your **Transcripts** grant (`Yes` or `No`). Browser OIDC sessions expire after 15 minutes without renewal.

If **Namespaces** is empty, send your team Admin your exact OIDC `issuer` and case-sensitive `subject` (email claims grant no access). Ask for the grants you need, then choose **Refresh access**.

Roles apply per namespace and do not imply one another.

| Grant | Allows |
| --- | --- |
| **Viewer** | Browse published graphs, list runs, read events, costs, and artifact metadata |
| **Operator** | Start and cancel runs, manage schedules and webhooks (requires an enabled graph account) |
| **Editor** | Deploy versions (`kora deploy`), switch defaults (`kora set-default`), and stage prompt candidates |
| **Transcripts** | Read saved inputs, saved results, attempt traces, and artifact previews (pair with **Viewer**) |
| **Approve** | Answer **Inbox** and **Commit reviews** items (pair with **Viewer** and **Transcripts**) |
| **Admin** | Manage namespace memberships and graph accounts (creating new identities requires an instance admin) |

To run published graphs and read their results, ask for **Viewer**, **Operator**, and **Transcripts** in that namespace.

## Connect the CLI or MCP

1. Sign in directly with OIDC and open **Your session → Access tokens**. If you used a `kora open` link, sign in again with OIDC to manage tokens.
2. Choose **Create CLI token** for `KORA_TOKEN` or **Create MCP token** for `KORA_MCP_TOKEN`. Each token lasts **8 hours** and uses your current permissions.
3. Choose **Copy token** before **Done**. The console shows the value once. For MCP, pass it and `KORA_URL` in the client's private environment.

The panel lists your active tokens by purpose, ID, creation time and expiry. To stop a client immediately, find its ID and choose **Revoke → Confirm revocation**. If you lost the value, revoke that token and create a replacement.

In an interactive `zsh` or `bash` shell, set your team HTTPS origin (plus `KORA_CA_BUNDLE` for a private CA) and read `KORA_TOKEN` silently so the secret stays out of shell history.

```sh
export KORA_URL="https://kora.team.example"
export KORA_NAMESPACE="default"
printf 'KORA_TOKEN: '
IFS= read -rs KORA_TOKEN
printf '\n'
export KORA_TOKEN
kora session
```

Expect your owner name and each namespace where you hold **Viewer** access with `transcripts=yes` or `transcripts=no`. Keep personal tokens out of logs and shared configs.

## Run the same graph in Personal and Team

With `kora worker --runtime local`, a Team server accepts the same [bounded DAGs](./graphs.md) as Personal. The **32-node limit** includes every possible subgraph iteration. Combine branches, joins, `node.transform` built-ins and the fixed `feedback_report` command. [Retries](./retries.md) allow up to three attempts for eligible agents, transforms and subgraphs. Branches and `feedback_report` do not accept `retry`.

Use `node.agent` for both scratch work and [trusted Git projects](./coding.md). All agents must match the worker's Claude Code, Codex or Pi selection. A project can supply `repo`, `rev`, committed `images` and `skills`, and permission for `mcp`. An Operator can also configure [weekly schedules](./automation.md) and [signed webhooks](./webhooks.md). Team keeps the separate agent-and-Inbox review flow.

Run `kora preflight graph.py --json` on the intended Team server. Local compilation alone cannot confirm project grants, worker configuration or support for a harness override. Check `installation.valid` and `executor` separately.

## Launch a published graph and check target history

In the console, choose **Graphs** beside your namespace, open a graph, review the pinned version and **Published input schema**, enter JSON parameter values, and choose **Start run**. From the CLI, inspect the version and pin it explicitly on trigger.

```sh
kora launchable-graphs support_topic --json
gv_id="gv_01J00000000000000000000001"
kora trigger support_topic --graph-version "$gv_id" \
  --param 'message="My parcel arrived three days late."' \
  --json
```

In **Runs**, team rows also show **Target** and **Graph service account**. Select a target key (or run `kora runs --target "$target_key"`) to see every run for that target across graphs and versions.

## Review waiting runs in Inbox and Commit reviews

When a run waits on `node.human_input` (one-hour expiry), open **Inbox** on **Your session** (or **Review in Inbox** on the waiting run). Inspect the question, saved JSON, **Run usage**, and **Versions and SHA-256 digests**, then choose **Approve and finish** or **Reject**. From the CLI, list items, inspect one item to read its `revision`, and respond.

```sh
kora inbox --namespace default --json
item_id="replace-with-item-id"
kora inbox "$item_id" --namespace default --json
rev_sha="replace-with-revision-from-item"
kora respond "$item_id" --namespace default \
  --revision "$rev_sha" --decision approve --comments "Verified against source." --json
```

When your server operator configured trusted local Git repositories, **Your session** also shows **Commit reviews**. Filter by **Pending**, **Approved**, **Rejected**, **Expired**, or **Invalidated**, compare **Original bound commit**, **Last observed head**, changed paths, and `bound_digests` against **Open run history (new tab)**, then choose **Approve commit** or **Reject** (CLI `kora bound-inbox` and `kora bound-respond`). If the branch moved before approval, Kora invalidates the wait with reason `candidate_moved` and rejects approval with `409 API006`.

For a local repair, open **Local repair diff and reports (untrusted)**. Compare the original failure with the verification report. In the checkout example, the test should wait for an update and keep its banner assertion. Reject a fixed sleep. A teammate other than the person who started the run has one hour to decide. A local approval leaves the developer's branch untouched.

### Authorize one draft pull request

By default **Approve commit** ends the local review. When a destination appears, compare the owner, repository, base branch and all four IDs with your administrator's settings. Reject any mismatch.

- **Approve simulation** runs the exercise locally. The PR number belongs to the simulator.
- **Approve draft PR** authorizes Kora to publish this exact commit on a new GitHub branch and open one draft. Repository automation may run. Kora never merges it.

After approval, set `run` to the run ID and check the saved action with **Viewer** access.

```sh
kora actions "$run" --namespace default --json
```

Match `approval_id`, `external_id` (repository ID), `bound_commit_sha` and `observed_head_sha` to the review. Look for `created` or `reconciled`, `confirmed_draft: true` and a PR number. Only GitHub mode includes a link. Refresh a pending result by reading again. If the outcome remains unknown or refused, ask the operator to check the branch and PR history before doing anything else.

### Enable the publisher on Team

Before starting a new run, the server operator configures [local repair](https://github.com/realkarych/kora/blob/master/examples/flaky-test/VERIFIER.md) and starts the [separate publisher](https://github.com/realkarych/kora/blob/master/examples/flaky-test/publisher/README.md). Keep `KORA_TEAM_REPAIR` set. Add the publisher socket and its exact target to the server environment. This example uses a local simulator.

```sh
export KORA_TEAM_REPAIR_PUBLISHER='{"socket":"/private/fixture/run/publisher.sock","target":{"mode":"simulation","owner":"fixture-owner","repository":"fixture-repository","repository_id":619,"base_branch":"main","app_id":10,"installation_id":11,"bot_account_id":704}}'
```

Restart `kora serve-team` after both sockets are ready. Use `mode` set to `github` only with the dedicated App publisher and its actual target. Keep the App key out of Team and worker settings. Existing local approvals cannot authorize publication.

## Expected limits in team mode

- Without **Transcripts**, `kora result`, `kora inputs`, `kora trace`, and artifact previews return `403 API005`. **Viewer** still reads run lists, events, costs, and artifact digests.
- Each run uses an Admin-enabled graph account. Your OIDC session stays in the browser. The local worker can execute tools with its operating system user's permissions. It saves patches for review without pushing changes.
- On a protected team graph, direct `kora deploy` of a changed prompt and direct `kora set-default` return `403`. Use `kora stage-candidate` from [Releases and rollback](./releases.md).
