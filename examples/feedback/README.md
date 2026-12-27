# Feedback classification example

The [graph](graph.py) takes four sample customer messages and labels each `billing` or `delivery`. The examples below cover replay, cost, manual deployment as `support_topics` and signed webhooks.

## Personal CLI quickstart

[Install Kora and sign in](https://realkarych.github.io/kora/install/) before running these commands. From a terminal in `examples/feedback`, run `kora up` to start a local service. Each new run uses your subscription.

```sh
kora up
kora run graph.py --idempotency-key feedback-001 \
  --param 'M1="My parcel is missing."' --param 'M2="I was charged twice."' \
  --param 'M3="Where is my invoice?"' --param 'M4="My shipment is late."'
```

Check the saved answer against the four messages. Expect `delivery` for M1 and M4 and `billing` for M2 and M3. A successful run means execution finished and the answer passed the output schema. You still need to check whether the labels are correct. Add `--json` to include the run ID, pinned version and usage alongside `output`.

**Find the saved answer again.** Plain output shows only the labels. With the service running, list the runs and replace `run_ID` with the ID of your run. These reads start no new work. If you chose a different state directory, use that path below.

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
kora runs --graph feedback
kora result run_ID --json
```

If a required input is missing, correct it and reuse the same idempotency key. An `API003` refusal leaves the key available. If you lose the response after acceptance, retry with the same key, graph and inputs. Choose a new key for new work.

To use **Pi with ChatGPT**, [set up Pi](https://realkarych.github.io/kora/install/#optional-pi-setup). Set `harness=Harness.PI` on every agent in your copy of the graph. Start with `kora up --pi` and use the same `kora run` command with a fresh idempotency key. Use `kora down` before changing harnesses or give each service a separate `--state-dir` and port.

## Retries and cost

Personal steps default to one attempt. To allow one automatic retry, import `Retry` from `kora.dsl` and add `retry=Retry(max_attempts=2)` to the `triage` agent in the feedback graph. The [step policy](../../design/graph.md#retry-a-step-or-repeat-a-check) allows 1–3 total attempts on eligible agents and built-in `op=` steps. Keep the fixed `cmd=` feedback report on one attempt.

The default policy covers `RetryOn.ATTEMPT_FAILED`, `RetryOn.ARTIFACT_INVALID`, `RetryOn.TIMEOUT` and `RetryOn.HARNESS_ERROR`. A provider limit stops the step. To retry only invalid answers, also import `RetryOn` and use `retry=Retry(max_attempts=2, retry_on=[RetryOn.ARTIFACT_INVALID])`. An answer that passes the schema but gets a label wrong will not trigger this retry.

An eligible failure repeats just that step with the same inputs once Kora verifies shutdown. A retry can consume more subscription usage. Replaying the original request with its key returns the same run even after retries run out. Look for `attempt.failed` followed by `node.queued` with a new attempt ID for that step in `kora events run_ID --json`.

Use `kora cost run_ID --json` for [recorded usage](../../design/data.md#cost-of-one-useful-result) across attempts, including failed and cancelled work. Result usage covers successful attempts. Missing usage stays unknown and subscription usage has no USD estimate. Personal deployment rejects `runtime.limits.budget_usd` (`API003` / `IR028`). An attempt limit bounds the number of tries and provides no dollar cap.

## Manual service and deployment

Before starting the optional foreground service, stop the personal service with `kora down` if it already uses port `8000`. Switch to a fresh terminal in the repository root and use a new private directory.

This example uses the [source install](https://realkarych.github.io/kora/install/#install-from-source) and `kora install-agent codex`. If you installed Codex yourself, set `codex` to the absolute path of the native executable. Run the parenthesized block in an interactive terminal with job control so `kora api` leads its process group (PID = PGID). Protect first-start stdout, which contains the only copy of the CLI and MCP credentials. Keep the file for restarts.

```sh
base="$HOME/.local/share/kora"
codex="$base/codex/0.179.0/codex"
(
  set -euC
  umask 077
  mkdir -m 700 "$base/manual"
  cd "$base/manual"
  KORA_PERSONAL_CODEX="$codex" exec "$base/app/bin/kora" api --port 8000 >credentials
)
```

When the service logs `api.serving_bound`, open a second terminal in the checkout. The following commands copy the feedback graph and rename its function to `support_topics` while keeping its input and output schemas. Use `kora deploy graph.py` directly or inspect the compiled JSON before deployment as shown here.

```sh
base="$HOME/.local/share/kora"
export PATH="$base/app/bin:$PATH" KORA_URL=http://127.0.0.1:8000 KORA_NAMESPACE=default
export KORA_TOKEN="$(sed -n 's/^KORA_TOKEN=//p' "$base/manual/credentials")"
mkdir "$HOME/my-kora-graph" &&
  sed 's/^def feedback(/def support_topics(/' examples/feedback/graph.py >"$HOME/my-kora-graph/graph.py" &&
  cd "$HOME/my-kora-graph"
kora compile graph.py --format json >graph.json
kora deploy graph.json
kora launchable-graphs support_topics
kora trigger support_topics --wait --idempotency-key support-topics-001 \
  --param 'M1="My parcel is missing."' --param 'M2="I was charged twice."' \
  --param 'M3="Where is my invoice?"' --param 'M4="My shipment is late."'
```

Omit `--wait` to get the start receipt immediately. Stop a foreground `kora api` with Ctrl-C.

### Open the console from automation

For browser automation, send `POST /api/v1/auth/login-links` to `$KORA_URL` with `Authorization: Bearer $KORA_TOKEN`, `Content-Type: application/json` and the exact body `{"destination":"session"}`. For a specific run, use `{"namespace":"default","run_id":"run_01J00000000000000000000000"}` with your run ID instead. Open the single-use `url` from the 201 response on the same origin. Keep the link and token out of logs.

### Receive a signed webhook locally

After publishing `support_topics`, stop the HTTP service. Use a trusted certificate for `127.0.0.1` and its matching private key. Restart in the same working directory with all HTTPS settings and a separate private directory for webhook keys. Replace the certificate paths below. Each restart writes stdout to a new private file and preserves the original `credentials` file.

```sh
(
  set -eu
  umask 077
  mkdir -p -m 700 "$base/webhook-keys"
  cd "$base/manual"
  output="$(mktemp ./startup.XXXXXX)"
  KORA_PERSONAL_CODEX="$codex" KORA_API_CONSOLE=1 \
    KORA_API_HTTPS_ORIGIN=https://127.0.0.1:8000 \
    KORA_API_TLS_CERT_FILE=/path/to/cert.pem KORA_API_TLS_KEY_FILE=/path/to/key.pem \
    KORA_API_WEBHOOK_SECRETS="$base/webhook-keys" \
    exec "$base/app/bin/kora" api --port 8000 >"$output"
)
```

In the second terminal keep `KORA_TOKEN` and `KORA_NAMESPACE`. The commands below use `jq` and `python3`. For a private CA, first export `KORA_CA_BUNDLE` with the path to the issuing CA file. The browser verifies the certificate independently.

Create a binding and provision its [signing key](../../design/trust.md#webhook-permissions) once. This example uses Python 3.9 or newer and refuses to overwrite an existing key.

```sh
export KORA_URL=https://127.0.0.1:8000
binding=$(kora webhook set support_topics orders --json | jq -er '.items[0].binding_id') &&
  key="$base/webhook-keys/WEBHOOK_$binding" &&
  (umask 077; python3 - "$key" <<'PY'
import base64, secrets, sys

with open(sys.argv[1], "xb") as file:
    file.write(b"whsec_" + base64.b64encode(secrets.token_bytes(32)))
PY
)
```

Send a [signed delivery](../../design/interfaces.md#receive-a-local-webhook) from the same terminal. The sender signs the exact bytes it posts and uses no bearer token.

```sh
python3 - "$key" <<'PY'
import base64, hmac, http.client, os, ssl, sys, time
from pathlib import Path

key = base64.b64decode(Path(sys.argv[1]).read_bytes().removeprefix(b"whsec_"))
body = b'{"M1":"Missing parcel","M2":"Double charge","M3":"Invoice?","M4":"Late shipment"}'
delivery = "orders-001"
stamp = str(int(time.time()))
signed = f"{delivery}.{stamp}.".encode() + body
signature = base64.b64encode(hmac.digest(key, signed, "sha256")).decode()
tls = ssl.create_default_context(cafile=os.getenv("KORA_CA_BUNDLE"))
client = http.client.HTTPSConnection("127.0.0.1", 8000, context=tls, timeout=10)
client.request("POST", "/api/v1/hooks/default/support_topics/orders", body, {
    "Content-Type": "application/json", "webhook-id": delivery,
    "webhook-timestamp": stamp, "webhook-signature": "v1," + signature,
})
response = client.getresponse()
print(response.status, response.read().decode())
client.close()
PY
```

A signing key authorizes submission only. For a graph schema rejection, a webhook `API003` omits field details because the sender lacks namespace read access. Inspect the schema with an authorized `kora launchable-graphs support_topics` session.

A new run returns 201. Repeat the sender block with the same delivery ID and body to replay it. The 200 receipt can still say `pending` after completion. Check `kora events run_ID` for the current state and `kora result run_ID` after success. Change the delivery ID for new work. Use `kora webhook pause support_topics orders` to block deliveries and retries, then `kora webhook resume support_topics orders` to accept them again.
