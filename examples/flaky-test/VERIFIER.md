# Verify one checkout edit over a private Unix socket

From a trusted Kora development checkout, prepare a disposable copy of
`tests/test_checkout.py`. Use the project's Python environment in both terminals.
The fixture is exactly the synthetic snippet from `check.py --params`, including
the final LF. The verifier treats this file and the proposed edit as data.

```sh
private=$(mktemp -d)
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
does not deploy a version or check worker readiness. The standalone verifier
and the Inbox graph require separate integration to attach evidence or
prepare a local change. The review decision sends nothing to GitHub.

Run the offline checks for both documents and the socket protocol.

```sh
KORA_TEST_DATABASES=sqlite uv run --offline --no-sync pytest -q tests/cli/test_flaky_verifier.py tests/cli/test_flaky_test_example.py
```
