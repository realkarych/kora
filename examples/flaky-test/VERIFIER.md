# Verify one checkout edit over a private Unix socket

From a trusted Kora development checkout, prepare a disposable copy of
`tests/test_checkout.py`. Use the project's Python environment in both terminals.
The fixture is exactly the synthetic snippet from `check.py --params`, including
the final LF. The verifier treats this file and the proposed edit as data.

```sh
private=$(mktemp -d)
private=$(cd "$private" && pwd -P)
mkdir "$private/tests"
.venv/bin/python -I -B examples/flaky-test/verifier.py --original > "$private/tests/test_checkout.py"
.venv/bin/python -I -B examples/flaky-test/verifier.py --digest > "$private/digest"
printf '%s\n' "$private"
.venv/bin/python -I -B examples/flaky-test/verifier.py --socket "$private/check.sock"
```

Wait for `ready`. The socket needs an unused absolute path in a directory
owned by the operator with mode 0700. It has mode 0600. In another terminal
at the checkout root, replace the sample directory with the printed path.

```sh
.venv/bin/python -I -B - /path/to/private <<'PY'
import json, secrets, socket, sys
from hashlib import sha256
from pathlib import Path

home = Path(sys.argv[1])
source = (home / "tests/test_checkout.py").read_bytes().decode()
digest = (home / "digest").read_text().strip()
for name in (None, "sleep.json", "wait.json"):
    proposal = (Path("examples/flaky-test") / name).read_bytes().decode() if name else None
    request = dict(version=1, nonce=secrets.token_hex(16), check_sha256=digest,
                   original=source, proposal=proposal)
    with socket.socket(socket.AF_UNIX) as peer:
        peer.settimeout(5)
        peer.connect(str(home / "check.sock"))
        peer.sendall(json.dumps(request, separators=(",", ":")).encode() + b"\n")
        with peer.makefile("rb") as stream:
            reply = json.loads(stream.readline(512 * 1024))
    assert reply["version"] == 1 and reply["nonce"] == request["nonce"]
    assert reply["check_sha256"] == digest
    assert reply["original_sha256"] == sha256(source.encode()).hexdigest()
    assert reply["proposal_sha256"] == (sha256(proposal.encode()).hexdigest() if name else None)
    print(reply["status"], reply["report"])
PY
```

Expect `reproduced`, `rejected`, then `verified`. Only the last response
contains replacement text. Stop the process with Ctrl-C. It removes its socket.
The demo leaves the disposable files unchanged.

Each connection carries one UTF-8 JSON line in each direction, up to 512 KiB
including LF. Invalid envelopes close without a verdict. A different original
cannot establish reproduction. [The checker](check.py) tests every proposed
edit against fresh orders, including missing updates and stale banners.
It limits proposal text to 512 bytes. Source and replacement are limited to
64 KiB each and the report to 2 KiB.

A caller must check version, nonce, pinned `check_sha256`, `original_sha256`
and `proposal_sha256` before using any result. Hash exact UTF-8 bytes, including
whitespace. A null proposal has a null digest. The verifier digest covers
`verifier.py` and `check.py` in that order. Restart after changing either file.

## Prepare the Team graph

[The review graph](review.py) asks Codex for one structured proposal and
sends it to Inbox. Its Python source uses `Runtime.LOCAL`, the runtime
supported by the DSL. Compiling it produces `runtime.runtime = "local"`.
The graph requests no tools or repository access. Stock local Team execution
does not establish general isolation.

The prepared checkout integration requires a Team installation explicitly
configured for Docker. From a pinned, reviewed checkout, use the same private
directory as above to save the [Docker export](export_docker.py).

```sh
uv run --offline --no-sync kora compile examples/flaky-test/review.py --format json
.venv/bin/python -I -B examples/flaky-test/export_docker.py > "$private/review.docker.json"
```

The exporter compiles the same source and changes only `runtime.runtime`
to `"docker"`. Both documents retain the same source digest. Pin the Docker
deployment by its returned `graph_version_id` when launching it. The export
does not deploy a version or check worker readiness. Without the separate setting below, the graph sends the proposal to the ordinary Inbox. Only the administrator can enable a verified local commit.

Run the offline checks for both documents and the socket protocol.

```sh
KORA_TEST_DATABASES=sqlite uv run --offline --no-sync pytest -q tests/cli/test_flaky_verifier.py tests/cli/test_flaky_test_example.py
```

## Prepare a commit for Inbox

For a local demonstration with a recorded answer, run the following from
the Kora checkout. The tests start both Team listeners in process. They
use a real private checker and bare Git repository and simulate the model
and container lifecycle. There is no live provider or GitHub connection.

```sh
KORA_TEST_DATABASES=sqlite uv run --offline --no-sync pytest -q \
  tests/team_authorization/test_local_repair.py tests/team_authorization/test_repair_publication.py
```

For an installed exercise, use a disposable [Team installation](../../design/architecture.md#preparing-a-verified-local-change)
with OIDC, a separately configured Docker Codex worker, Git 2.43+ and
`jq`. A live worker may use paid model access. The server operator runs the
verifier above under the server account and keeps it running. Use the printed
absolute directory as `private` in the next terminal. Do not use an existing
developer repository. The bare copy must be private and writable by the server.

### 1. Create the local baseline

Create a local baseline from the exact test printed by the verifier.
Use a new directory and a clean Git configuration. The example needs no remote.

```sh
mkdir -p "$private/source/tests"
cp "$private/tests/test_checkout.py" "$private/source/tests/"
git -C "$private/source" init -q --initial-branch=main
git -C "$private/source" add tests/test_checkout.py
git -C "$private/source" -c user.name=Example -c user.email=example@example.invalid \
  -c commit.gpgSign=false commit -qm 'Reproduce the checkout race'
git clone -q --bare --no-local "$private/source" "$private/checkout.git"
git -C "$private/checkout.git" remote remove origin
base=$(git -C "$private/checkout.git" rev-parse main)
```

### 2. Publish the graph

An Editor publishes the Docker export on that installation. Ask the
namespace Admin to enable the graph account. Give the operator the
returned version ID. Keep every user's CLI token separate.

```sh
kora deploy "$private/review.docker.json" --json > "$private/release.json"
version=$(jq -er .graph_version_id "$private/release.json")
```

### 3. Configure the repair

On the server host, with the approved version in `version`, pin the local
repository, file and check. The binding admits one explicit manual request.
Use the same checkout, environment and Git search path as the server.

```sh
export KORA_TEAM_REVIEW_REPOSITORIES=$(jq -cn --arg dir "$private/checkout.git" '{checkout:$dir}')
jq -cn --arg version "$version" --arg base "$base" --arg socket "$private/check.sock" \
  --arg digest "$(cat "$private/digest")" \
  '{graph_version:$version, repo:"checkout", path:"tests/test_checkout.py",
    base_commit:$base, check_socket:$socket, check_sha256:$digest}' > "$private/repair.json"
export KORA_TEAM_REPAIR=$(cat "$private/repair.json")
key=$(.venv/bin/python -I -B - <<'PY'
import json, os
from kora.standalone.local_repair import read_repair

print(read_repair(os.environ["KORA_TEAM_REPAIR"],
                  json.loads(os.environ["KORA_TEAM_REVIEW_REPOSITORIES"]),
                  os.get_exec_path()).key)
PY
)
printf '%s\n' "$key"
```

By default leave `KORA_TEAM_REPAIR_PUBLISHER` unset. For a draft, first
[connect the publisher](publisher/README.md#connect-team) to this same bare
copy and base. Include its setting **before** launching the run. The disposable
base above has no GitHub counterpart. Use the loopback fixture for this exercise.

Restart `kora serve-team` with the selected settings.
Wait for the bound worker to register. Give the Operator the version and key.
No repository access or checker credentials need to go to the worker.

### 4. Start one attempt

The Operator checks the [confirmed issue](../ci-intake/README.md) and
starts that exact graph. Use the values from steps 2 and 3 for `version`
and `key`. Retain the original JSON inputs and key for an interrupted retry.

```sh
params=$(.venv/bin/python -I -B examples/flaky-test/check.py --params)
kora trigger review_checkout_repair --namespace default --graph-version "$version" \
  --idempotency-key "$key" --param "job=$(printf '%s' "$params" | jq -c .job)" \
  --param "snippet=$(printf '%s' "$params" | jq -c .snippet)" \
  --param "log=$(printf '%s' "$params" | jq -c .log)" --json
```

A mismatched original or absent verifier blocks the start. After one model
turn, a rejected edit ends the run without a review. Only a verified proposal
can create a private `kora/review/<run-id>` branch. The working tree and
`main` stay unchanged. An idempotent replay returns the same receipt.

### 5. Review the commit

A different teammate with Viewer, transcripts and approve opens **Commit
reviews** in the console or uses `kora bound-inbox --namespace default --json`.
Review the exact commit, diff, original failure and verification report.
Decide within one hour. A moved or missing branch blocks approval.
**Approve commit** ends local review. If the question offers a draft, verify
the mode, owner, repository, base branch and IDs. **Approve simulation**
authorizes a local exercise. Only **Approve draft PR** permits GitHub writes.
Reject unexpected destinations.

### 6. Check the draft outcome

For a review with a destination, set `run` to the ID returned by the trigger.

```sh
kora actions "$run" --namespace default --json
```

[Compare the recorded action](publisher/README.md#check-the-result) with
the approval. A successful run alone cannot confirm a draft.
The [next exercise](learning/README.md)
uses a separate decision for a proposed change to the graph.
