---
title: "Use a team Kora instance"
description: "Sign in to an OIDC-enabled team Kora server, request namespace roles, launch published graphs, and answer Inbox reviews."
sidebar: { label: "Team use" }
---

This guide assumes your team already runs an HTTPS Kora server with OIDC sign-in, user identities, and configured graph accounts. If you are setting up the bundled Compose stack yourself, read [Self-hosted team setup](./team-setup.md) first because that stack starts without OIDC or a live agent worker.

## Sign in and request namespace roles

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

## Connect the CLI with a team token

Direct OIDC browser sessions can mint 8-hour CLI or MCP tokens through `POST /api/v1/auth/tokens` (sending `{"purpose":"cli"}` or `{"purpose":"mcp"}`, your same-origin session cookies, and `X-CSRF-Token` matching `__Host-kora_csrf`). There is no token button in the console UI yet. Revoke a token with `DELETE /api/v1/auth/tokens/{token_id}`.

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

## Launch a published graph and check target history

In the console, choose **Graphs** beside your namespace, open a graph, review the pinned version and **Published input schema**, enter JSON parameter values, and choose **Start run**. From the CLI, inspect the version and pin it explicitly on trigger.

```sh
kora launchable-graphs support_topic --json
gv_id="gv_01J00000000000000000000001"
kora trigger support_topic --graph-version "$gv_id" \
  --idempotency-key ticket-123 \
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

Approving an **Inbox** or **Commit reviews** item finishes only that review step in Kora. It does not push code, open a pull request, or merge a branch.

## Expected limits in team mode

- Without **Transcripts**, `kora result`, `kora inputs`, `kora trace`, and artifact previews return `403 API005`. **Viewer** still reads run lists, events, costs, and artifact digests.
- Team graphs run under their Admin-enabled graph account and never receive your OIDC session. In the current team profile, graphs run without tools or Git push credentials.
- On a protected team graph, direct `kora deploy` of a changed prompt and direct `kora set-default` return `403`. Use `kora stage-candidate` from [Releases and rollback](./releases.md).
