---
title: "Receive signed local webhooks"
description: "Run a local HTTPS Kora server with webhook signing keys, send a Standard Webhooks HMAC-SHA256 delivery, and pause or resume bindings."
sidebar: { label: "Local webhooks" }
---

To let a local script trigger the active default version of `classify_support` over HTTPS without giving that script your bearer token, enable local webhooks on a manual foreground `kora api` instance. A webhook signing key authorizes run submission for one binding and cannot read outputs, events, or schema details.

## Start kora api with HTTPS and a keys directory

Local webhooks require HTTPS on `127.0.0.1` with a fixed nonzero `--port`, a TLS certificate and unencrypted private key for `127.0.0.1`, a private directory (`0700`) outside Git for `KORA_API_WEBHOOK_SECRETS`, and Python 3.9 or newer on `PATH` for the setup and sender snippets below. If `kora up` uses port `8000`, stop it first with `kora down`.

In Terminal 1, run this parenthesized block in an interactive terminal with job control so `exec` makes `kora api` the process group leader (`PID = PGID`). Replace `cert_file` and `key_file` with your certificate paths. The block uses the source-install executable (`"$base/app/bin/kora"`) and the `kora install-agent codex` location (`"$base/codex/0.179.0/codex"`). On a package install, replace `"$base/app/bin/kora"` with `kora` or your package's absolute `kora` path.

```sh
cert_file="/path/to/cert.pem"
key_file="/path/to/key.pem"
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

## Create a binding and its signing key

In Terminal 2, connect to the HTTPS server (set `KORA_CA_BUNDLE` if your certificate uses a private CA), deploy `$HOME/kora-tutorial/graph.py` into `$base/manual`, and create the `inbox_events` binding. Graph and trigger names accept 1 to 64 lowercase ASCII letters, digits, or underscores starting with a letter.

```sh
base="$HOME/.local/share/kora"
export KORA_URL=https://127.0.0.1:8000 KORA_NAMESPACE=default
export KORA_TOKEN="$(sed -n 's/^KORA_TOKEN=//p' "$base/manual/credentials")"
export KORA_CA_BUNDLE=/path/to/ca.pem
kora deploy "$HOME/kora-tutorial/graph.py" --json
kora webhook set classify_support inbox_events --json
```

`kora webhook set --json` returns the binding record.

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

Copy `binding_id` into `binding`, then generate `WEBHOOK_<binding_id>` inside `$base/webhook-keys` (outside Git) with mode `0600`. Opening with `"xb"` refuses to overwrite an existing key. Keep this file out of Git and logs.

```sh
binding="01J00000000000000000000001"
key="$base/webhook-keys/WEBHOOK_$binding"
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

From Terminal 2, sign and POST the JSON parameters to `/api/v1/hooks/default/classify_support/inbox_events` using Standard Webhooks headers (`webhook-id`, `webhook-timestamp` within five minutes, and `webhook-signature`). The first accepted delivery starts a run and uses your model subscription.

```sh
python3 - "$key" <<'PY'
import base64, hmac, http.client, os, ssl, sys, time
from pathlib import Path

key = base64.b64decode(Path(sys.argv[1]).read_bytes().removeprefix(b"whsec_"))
body = b'{"message":"My parcel arrived three days late."}'
delivery = "inbox-001"
stamp = str(int(time.time()))
signed = f"{delivery}.{stamp}.".encode() + body
signature = base64.b64encode(hmac.digest(key, signed, "sha256")).decode()
tls = ssl.create_default_context(cafile=os.getenv("KORA_CA_BUNDLE"))
client = http.client.HTTPSConnection("127.0.0.1", 8000, context=tls, timeout=10)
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

Manage the binding from Terminal 2. Pausing rejects deliveries and retries with `403`, while already accepted runs finish.

```sh
kora webhook show classify_support inbox_events
kora webhook pause classify_support inbox_events
kora webhook resume classify_support inbox_events
```

Stop `kora api` in Terminal 1 with Ctrl-C when done.
