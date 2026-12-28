---
title: "Receive signed webhooks"
description: "Configure a signing key on a personal or Team HTTPS server, send a Standard Webhooks delivery and check replay."
sidebar: { label: "Signed webhooks" }
---

A signed delivery starts the current default version of `classify_support`. Give the sender a signing key for one binding. The key grants no access to results, events or schemas. Keep user tokens and cookies out of delivery requests. Choose one server setup below.

## Configure the Team server

1. Enable OIDC on [`kora serve-team`](./team-setup.md). Set `KORA_TEAM_WEBHOOK_SECRETS` to an absolute directory outside Git, owned by the server user with mode `0700`. In Compose, use an override to mount it read-only on `serve-team` and pass the in-container path to that service only. Restart the server.
2. Publish the graph and have an Admin enable its graph account. Use a [Team CLI token](./team.md) with **Operator** to manage bindings and **Viewer** to see the binding ID. Set `KORA_URL` to the user-facing HTTPS origin and `KORA_NAMESPACE=default` for this example. Set `KORA_CA_BUNDLE` for a private CA.
3. Skip the personal setup and continue with **Create a binding and its signing key**. Send deliveries to the primary HTTPS listener. Kora checks the binding owner's current permissions and graph account on each delivery, even after the setup token expires.

## Configure the personal HTTPS server

Local webhooks require HTTPS on `127.0.0.1` with a fixed nonzero `--port`, a TLS certificate and unencrypted private key for `127.0.0.1`, a private directory (`0700`) outside Git for `KORA_API_WEBHOOK_SECRETS`, and Python 3.9 or newer on `PATH` for the setup and sender snippets below. If `kora up` uses port `8000`, stop it first with `kora down`.

For a local test only, create a short-lived certificate with OpenSSL supporting `-addext`. The IP must be in the subject alternative name (SAN). Use a new directory outside Git. Trust `cert.pem` only for this client via `KORA_CA_BUNDLE` and keep `key.pem` private.

```sh
(
  set -eu
  umask 077
  mkdir "$HOME/kora-local-tls"
  cd "$HOME/kora-local-tls"
  openssl req -x509 -newkey rsa:2048 -nodes -days 2 \
    -subj '/CN=127.0.0.1' -addext 'subjectAltName=IP:127.0.0.1' \
    -keyout key.pem -out cert.pem
)
```

In Terminal 1, run this parenthesized block in an interactive terminal with job control so `exec` makes `kora api` the process group leader (`PID = PGID`). Replace `cert_file` and `key_file` with your certificate paths. The block uses the source-install executable (`"$base/app/bin/kora"`) and the `kora install-agent codex` location (`"$base/codex/0.179.0/codex"`). On a package install, replace `"$base/app/bin/kora"` with `kora` or your package's absolute `kora` path.

```sh
cert_file="$HOME/kora-local-tls/cert.pem"
key_file="$HOME/kora-local-tls/key.pem"
(
  set -eu
  umask 077
  base="$HOME/.local/share/kora"
  mkdir -p -m 700 "$base/manual" "$base/webhook-keys"
  cd "$base/manual"
  if [ -s credentials ]; then
    output="$(mktemp ./startup.XXXXXX)"
  else
    output="credentials"
  fi
  KORA_PERSONAL_CODEX="$base/codex/0.179.0/codex" \
    KORA_API_CONSOLE=1 \
    KORA_API_HTTPS_ORIGIN=https://127.0.0.1:8000 \
    KORA_API_TLS_CERT_FILE="$cert_file" \
    KORA_API_TLS_KEY_FILE="$key_file" \
    KORA_API_WEBHOOK_SECRETS="$base/webhook-keys" \
    exec "$base/app/bin/kora" api --port 8000 >"$output"
)
```

Wait for `api.serving_bound` on stderr. If the first start fails before writing tokens, `credentials` stays empty and the next run recreates it cleanly. Once `credentials` is nonempty, restarts write stdout to a new `startup.*` file and leave `credentials` untouched.

In Terminal 2, connect to the personal server and deploy `$HOME/kora-tutorial/graph.py`. Set `KORA_CA_BUNDLE` if your certificate uses a private CA.

```sh
base="$HOME/.local/share/kora"
export KORA_URL=https://127.0.0.1:8000 KORA_NAMESPACE=default
export KORA_TOKEN="$(sed -n 's/^KORA_TOKEN=//p' "$base/manual/credentials")"
export KORA_CA_BUNDLE=$HOME/kora-local-tls/cert.pem
kora deploy "$HOME/kora-tutorial/graph.py" --json
```

## Create a binding and its signing key

For either server, create `inbox_events` with the CLI. Graph and trigger names start with a lowercase ASCII letter and contain up to 64 lowercase ASCII letters, digits or underscores.

```sh
kora webhook set classify_support inbox_events --json
```

Use the `binding_id` from the response.

```json
{
  "items": [
    {
      "name": "inbox_events",
      "binding_id": "01J00000000000000000000001",
      "paused": false
    }
  ]
}
```

Run the key generation step as the server user on the host. For Team, set `key_dir` to the host directory mounted at `KORA_TEAM_WEBHOOK_SECRETS`. For Personal, use `key_dir="$base/webhook-keys"`. Replace `binding` below. The script creates a private `WEBHOOK_<binding_id>` file (`0600`) and refuses to overwrite an existing key. Give the trusted sender a private copy through a secure channel.

```sh
binding="01J00000000000000000000001"
key="${key_dir:?Set key_dir to the private signing key directory}/WEBHOOK_$binding"
(
  umask 077
  python3 - "$key" <<'PY'
import base64, secrets, sys

with open(sys.argv[1], "xb") as file:
    file.write(b"whsec_" + base64.b64encode(secrets.token_bytes(32)))
PY
)
```

## Send a signed delivery and test replay

On the sender, set `key` to the private key file and export `KORA_URL` with the server's HTTPS origin. Export `KORA_CA_BUNDLE` for a private CA. The example uses the `default` namespace. Standard Webhooks signs the delivery ID, timestamp and exact body using HMAC-SHA256. Keep the timestamp within five minutes of the server clock. An accepted run may incur model charges.

```sh
python3 - "$key" <<'PY'
import base64, hmac, http.client, os, ssl, sys, time
from pathlib import Path
from urllib.parse import urlsplit

key = base64.b64decode(Path(sys.argv[1]).read_bytes().removeprefix(b"whsec_"))
body = b'{"message":"My parcel arrived three days late."}'
delivery = "inbox-001"
stamp = str(int(time.time()))
signed = f"{delivery}.{stamp}.".encode() + body
signature = base64.b64encode(hmac.digest(key, signed, "sha256")).decode()
tls = ssl.create_default_context(cafile=os.getenv("KORA_CA_BUNDLE"))
origin = urlsplit(os.environ["KORA_URL"])
if origin.scheme != "https" or not origin.hostname:
    raise ValueError("Set KORA_URL to the HTTPS origin")
client = http.client.HTTPSConnection(origin.hostname, origin.port, context=tls, timeout=10)
url = "/api/v1/hooks/default/classify_support/inbox_events"
client.request("POST", url, body, {
    "Content-Type": "application/json",
    "webhook-id": delivery,
    "webhook-timestamp": stamp,
    "webhook-signature": "v1," + signature,
})
response = client.getresponse()
print(response.status, response.read().decode())
client.close()
PY
```

Confirm three responses.

- First delivery returns HTTP `201` with `run_id` and the active default `graph_version_id`.
- Repeating the same script with `delivery = "inbox-001"` and identical `body` returns HTTP `200` with the original receipt (`"status": "pending"` even after completion) without creating a second run. Changing `body` with the same `delivery` returns `409 API004`.
- Check actual run state and output from your CLI session (`kora events "$run_id"` and `kora result "$run_id"`). Invalid parameters return `422 API003` without field details to the webhook caller.

## Pause, resume, and stop

Manage the binding from the authenticated CLI. Pausing rejects deliveries and retries with `403`, while already accepted runs finish.

```sh
kora webhook show classify_support inbox_events
kora webhook pause classify_support inbox_events
kora webhook resume classify_support inbox_events
```

For the personal example, stop `kora api` in Terminal 1 with Ctrl-C when done.

## Request a checkout repair with kora-fix

A Team administrator can authorize one engineer to request a repair by labelling one GitHub issue. The sender checks the pinned failed Actions attempt and sends local checkout parameters. Issue text and CI logs stay out of the model input. A successful request can consume model quota.

**Check the installation.** Use an OIDC-enabled server with a dedicated writable bare copy, a trusted checker, an enabled graph account and a registered Docker Codex worker. The primary HTTPS origin must use `127.0.0.1`. The server must see that same client address for binding management and delivery. A published container port alone does not establish this.

1. Follow the [adapter setup](https://github.com/realkarych/kora/blob/master/examples/ci-intake/github-label.md) from a trusted checkout matching your server. Give the separate GitHub App read access to Metadata, Actions and Issues for one repository. Keep its key and webhook secret private.
2. With ingress off, have the intended Operator with Viewer access create and pause the new `checkout_issue` binding on `default/review_checkout_repair`. Use `kora session --json` to get the Operator's `owner`. Verify the engineer controls this account. A repeated `set` can change the owner.
3. Set identical `KORA_TEAM_REPAIR` and `KORA_TEAM_REPAIR_LABEL` JSON on the server and adapter. The label record pairs `binding_id` and `owner_id` with `repository_id`, `issue_id`, `issue_number`, `sender_id`, `run_id` and `attempt`. Check those associations independently. Restart Team, verify the pinned version, then resume the binding and enable ingress.

Use these commands on the Team host to inspect or stop delivery.

```sh
kora webhook show review_checkout_repair checkout_issue --namespace default --json
kora webhook pause review_checkout_repair checkout_issue --namespace default --json
```

During label admission, Team uses the configured graph version even if the default changes and refuses manual starts of that version. A retry or repeated label with unchanged settings returns the same receipt after fresh checks. Pause stops new deliveries and retries. It leaves accepted work running.

A different authorized teammate opens **Commit reviews** and checks the user ID, issue, failed run and attempt against the local diff and reports. If publication is configured, verify the destination and whether the review permits a live draft or a simulation. A label alone never approves publication.
