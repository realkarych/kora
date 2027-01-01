---
title: "Run five extensions in Personal"
description: "Submit a poll item, scope a secret, resume a durable wait, evaluate a result and inspect a simulated publication."
sidebar: { label: "Personal extensions" }
---

Start [Personal](./install.md) with `kora up`. Run these commands from the repository root with Python 3 and the same state directory as the service. Use a fresh graph version for the first run. The [example files](https://github.com/realkarych/kora/tree/master/examples/personal-extensions) need no provider credentials. Only install code you trust. Modules run with the service account's local permissions.

## Install three steps and an evaluator

The compiler reads the graph statically. Each `node.step` and `node.evaluate` pins the SHA-256 of one Python source file. Compare the printed hashes with `graph.py`. The worker verifies the installed bytes before launch. Changing a module requires a new pin and deployment.

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
example=examples/personal-extensions
version=$(kora deploy "$example/graph.py" --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["graph_version_id"])')
for node in read write append check; do
  kora extensions install "$version" "$node" "$example/$node.py" --json
done
printf '%s' 'demo-only-token' | kora secrets set "$version" write token --json
```

Use a secret manager's stdout for real credentials. Set the same alias again to rotate it. Personal stores private files in the state directory. Only the selected version and node receive the declared alias over stdin. Keep secret values out of source, parameters, command arguments, results and events. Scope limits delivery. A local Python program can still access files as the service user.

Modules use the standard library, read one JSON request with `input`, `step_idempotency_key` and `secrets`, and print one JSON object matching `output_schema`. The sample starts at 40. The `read_only` step reads the input. The `idempotent_write` step checks its token and stable key and adds one. A real integration must deduplicate writes by that key. The `non_idempotent_write` step adds one again and disallows automatic retries. Both writes are simulated.

## Deliver a trigger and resume the same run

For an external sender, follow [signed webhooks](./webhooks.md) with graph `personal_extensions` and parameters `{"value":40}`. Select the installed version as default first. For a trusted local poller, submit one `kora.extensions.PollItem` as shown below. The caller owns polling and saves its cursor after acceptance. Repeating the same sender and delivery key with identical data returns the original receipt. Use a fresh delivery key for another run.

```sh
run_id=$(kora poll personal_extensions "$version" demo --json < "$example/item.json" | python3 -c 'import json,sys; print(json.load(sys.stdin)["run_id"])')
kora events "$run_id" --json
```

Repeat the events command until `release` reports `node.waiting`. The `node.wait` subscription survives `kora down` and `kora up`. Its 600-second deadline keeps running while offline. Deliver the event before expiry. The payload becomes the node output. A wrong event or invalid payload leaves the wait open. Expiry fails the node. To stop instead, run `kora cancel "$run_id"`.

```sh
printf '%s' '{"value":42}' | kora runs signal "$run_id" release confirmed --json
kora result "$run_id" --wait --json
kora actions "$run_id" --receipt
```

For `command_failed`, check the same step in `kora events`. A `wait.timed_out` event records expiry. A late signal returns `API006` and cannot reopen the wait.

Operators can also call `POST /api/v1/namespaces/default/runs/{run}/signal` with `{"node":"release","event":"confirmed","payload":{"value":42}}` or use `kora_signal_run` on the operating MCP server with the same fields plus `namespace` and `run_id`.

## Inspect the evaluation and dry run

The evaluator returns `outcome` equal to `pass` for 42 and `fail` otherwise. It can also report `incomplete` or `error`. These are output data. The example publishes the verdict for every outcome.

`node.publish` defaults to `mode="dry_run"`. Try `github:reports`, `github_issue:reports`, `gitlab:reports`, `confluence:reports` or `telegram:reports` as the destination and repeat deployment and installation. Telegram reports `created`. The others verify simulated readback and report `reconciled`. The receipt has `dry_run=true`. No external request is sent. Copy the returned `intent_digest` into the lookup command. Remove local bindings only after all runs using them finish.

```sh
kora actions "$run_id" --lookup "$intent_digest" --receipt
kora secrets remove "$version" write token
for node in read write append check; do
  kora extensions remove "$version" "$node"
done
```

## Publish a live result in Personal mode

Set `KORA_PERSONAL_PUBLISHERS` on the service to the path of a private JSON file you own. Create it outside the workspace with permissions `0600`. Replace the example values with your repository, its numeric ID, the publishing account ID and a fine-grained token. Keep the token out of the graph and agent inputs. Restart the service after changing bindings.

```json
{
  "targets": [
    {
      "target": {
        "name": "github_issue:tracker",
        "kind": "github_issue",
        "repo": "team/widgets",
        "repository_id": "32",
        "account_id": "45",
        "allowed_labels": ["bug"],
        "notify_mentions": ["alice"],
        "require_approval": false,
        "personal_direct": true
      },
      "secret": "<fine-grained GitHub token>"
    }
  ]
}
```

Personal can also use an existing GitHub CLI login for GitHub.com. Keep the example's `target` in the private file, remove `secret` and add the following `gh` field alongside `target`. Use the exact login for `account_id` and the absolute path to a trusted `gh` executable outside the workspace. The service user must already be signed in to GitHub CLI with that login.

```json
{
  "gh": {
    "hostname": "github.com",
    "user": "octocat",
    "executable": "/opt/homebrew/bin/gh",
    "operations": ["issues", "mentions"]
  }
}
```

Use `["issues"]` if the target has no mention recipients. For draft PRs use `["drafts"]` and configure `base_branch` on the target. Omit both `app` and `secret` when using `gh`. Restart the service after replacing the executable.

Use a GitHub CLI OAuth login or a fine-grained token in the service user's default GitHub CLI configuration. The login may have broader permissions than Kora needs. The service [selects the named login](https://cli.github.com/manual/gh_auth_token) for each operation and checks the account and repository. It ignores `GH_TOKEN`, `GITHUB_TOKEN` and `GH_CONFIG_DIR`. Kora leaves the active account unchanged and never saves the token. Failed checks stop the operation.

For an issue, pass a structured input named `data` containing `title`, `body` and a stable field such as `key`. Set `destination="github_issue:tracker"`, `mode="live"`, `dedup_key="inputs.data.key"`, `labels=["bug"]`, `notify_inbox=True` and `notify_mentions=["alice"]` on `node.publish`. GitHub must already have the label. You can configure up to 16 labels and eight logins per step. The service checks these against the target's lists.

A static key also works. Across runs of this graph at the same destination, Kora verifies an existing GitHub item before reusing it. Choose `on_existing="skip"` or `"fail"` to change the default `"reuse"`. For a confirmed issue Kora posts mentions in a separate comment. A comment retry never creates another issue. `requested` records an attempt and `delivered` confirms the comment. GitHub controls delivery to each person.

The publishing account must be able to read all repository issues through GraphQL and REST. Before creating an issue, Kora reads all open and closed issues twice, including issues whose labels changed. For a unique match, Kora checks the issue and its author on GitHub. To confirm the current run, the title, body and labels must still match. Keep the markers in the body intact. After a lost response, a matching key alone cannot confirm the current run.

Kora checks up to 3,200 issues using at most 40 GraphQL requests and 32 MiB of responses. The operation has 45 seconds, so large issues or a slow connection can stop it earlier. If the reads disagree, a match is ambiguous or the check cannot finish, Kora creates nothing. Inspect the action and GitHub before intervening. An uncertain write is never sent again. Use one Personal installation per key. Another writer can still create an issue between the last check and publication.

Copy the `pinb_` item ID to `item_id` before acknowledging the receipt. Continue with `--cursor` and the same filters if the response includes a `next_cursor`.

```sh
kora actions "$run_id" --json
kora personal-inbox --status unread --limit 50 --json
kora personal-inbox ack "$item_id" --json
```

A live `github` target requires a nonempty `change` from a VcsRef. If you supply a command check, it must pass on that exact patch. Kora opens a draft PR and never merges it.

The `dead_code` and `component_hardening` examples set `dedup_key="inputs.change.patch_sha256"`. Within the same namespace, graph and destination, Kora verifies and reuses an open draft for a byte-identical checked patch even if the agent describes the problem differently. A different Git diff gets a new key. Changing the base commit only affects the key when it changes the diff bytes. Older drafts with different manual keys stay separate.

A live `telegram` target sends the input's `text` within the configured UTF-8 byte limit. Unconfigured destinations fail. GitLab and Confluence support preview only. Reading results and actions never repeats a publication.

## Process a bounded list in Personal

Use `node.discover("files", items=select(PARAMS, "channels"), extensions=[".mp4"])` to list local files under named subdirectories of `KORA_MEDIA_ROOT`. Supply channel names as a JSON array. Each item includes its channel, relative file path and a stable ID equal to that path. Use immutable filenames. Pass the list to `node.state_filter("new_files", items=select(files.output, "items"), state_key="seen")`.

Use `node.fan_out("read", items=select(new_files.output, "items"), body=inspect_file, max_items=10, max_parallel=2, skip_failures=True, state_key="seen")`. Define `inspect_file` as a single-step `@subgraph` that reads one item through `PARAMS` and returns an `Export` of its structured output. Limit the input with `node.rank` before mapping if overflow is expected. Kora rejects excess items and nested fan-out.

Collection preserves input order. An empty list succeeds. Skipping failures requires at least one success for a nonempty list. Add `include_indices=True` to return the original zero-based positions of successful items in `indices`. For example, if the second of three items fails, `items` contains two results and `indices` is `[0, 2]`.

With `state_key`, the default records each success immediately, even for an empty answer. Add `commit_on="run_success"` to record successful items only when the entire run succeeds. Failed items remain eligible. Inspect recent keys with `kora state show video_ideas --json`. To select by score, use `node.rank("top", items=select(read.output, "items"), flatten="ideas", score="score", dedup_by="key", limit=3)`.

## Check ideas from video

### Search YouTube by topic

Use [`youtube_ideas`](https://github.com/realkarych/kora/tree/master/infra/graphs/youtube_ideas) to find new talks and demos. Give Personal Codex live web search and a player that can show frames without asking for approval. The viewing step enables MCP, so use a profile safe for untrusted pages. Register `project` at `master` for the separate documentation step and configure `github_issue:tracker` with the two labels in the graph. No media directory is needed.

The example can open live issues. Review the graph and checker first. Run these commands from the repository root on the Personal host. Reinstall the checker for each new version.

```sh
kora preflight infra/graphs/youtube_ideas/graph.py --json
version=$(kora deploy infra/graphs/youtube_ideas/graph.py --json | jq -er '.graph_version_id')
kora extensions install "$version" checked infra/graphs/youtube_ideas/checked.py --json
kora trigger youtube_ideas --graph-version "$version" --param 'query="Agent factories"' --json
```

Open the run. `search` ranks candidates, then Kora removes duplicates and watched IDs. `watch` tries up to ten videos. If a player is missing, read the agent's error under `no_evidence`. If the search fails, `no_new` shows its error. An empty `no_new` means there were no new matches.

With evidence, the curator compares observations with the project and proposes up to three distinct issues. Check the timestamp links in each issue. The checker verifies IDs and time bounds, but a human can still spot a misread demo. A successful run remembers watched videos even when none suggest a change. Blocked videos stay eligible for another attempt. See [setup, mentions and scheduling](https://github.com/realkarych/kora/tree/master/infra/graphs#search-youtube-twice-a-week).

### Review existing recordings

The [`video_ideas` example](https://github.com/realkarych/kora/tree/master/infra/graphs) reads up to ten videos per run. Set `KORA_MEDIA_ROOT` and make `ffprobe` and `ffmpeg` available on the service PATH. The reader uses `Input("item", PARAMS)`, `media=["inputs.item.file"]` and `media_mode=MediaMode.FRAMES`. The model gets [timestamped frames](./coding.md) without audio. Both the reader and the batch curator use `tools=False`. Supply an optional `author_context` with a project description and up to eight existing, resolved or rejected ideas.

After deploying, review the checker and install it for the returned version before the first run. Run from the repository root on the Personal host with the service’s `KORA_STATE_DIR`.

```sh
kora extensions install "$version" checked infra/graphs/video_ideas/checked.py --json
```

The checker validates observation references before publication and attaches the original filenames. Verify content and timestamps against the frames yourself. Invalid references prevent publication and leave videos eligible for another run. If publication fails partway through, inspect earlier issues before retrying. A new description of the same idea can receive a different key.
