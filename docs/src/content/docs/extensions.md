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

`node.publish` uses an offline publisher. Try `github:reports`, `gitlab:reports`, `confluence:reports` or `telegram:reports` as the destination and repeat deployment and installation. Telegram reports `created`. The others verify simulated readback and report `reconciled`. The receipt has `dry_run=true`. No external request is sent. Copy the returned `intent_digest` into the lookup command. Remove local bindings only after all runs using them finish.

```sh
kora actions "$run_id" --lookup "$intent_digest" --receipt
kora secrets remove "$version" write token
for node in read write append check; do
  kora extensions remove "$version" "$node"
done
```
