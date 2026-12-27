# Simulated draft publisher

This optional process copies a single approved local Git repair to an HTTPS
simulator on 127.0.0.1 and opens one draft for human review. It starts only
with explicit administrator configuration and the `--simulate` flag.
There is no live GitHub mode, credential input, remote Git access or merge
operation. The local review commit proves which bytes were checked. Only the
simulator can attest to the synthetic App account.

## Run the self-contained exercise

From the repository root with the installed Kora environment, run

~~~sh
KORA_TEST_DATABASES=sqlite uv run --offline --no-sync pytest -q tests/cli/test_flaky_publisher.py
~~~

The tests prepare a dedicated bare repository, commit a replacement, issue a
loopback certificate and run a simulated GitHub API. The shared Kora publisher
client connects to the example over a private Unix socket. The tests compare
the requests with real Git object IDs and simulate failed or lost responses,
conflicting history and changes to approval, destination or source.

## Start the executable with a separate test fixture

Give the process a trusted environment with Git on PATH, a dedicated test CA
and a bare copy containing the local review ref. Use a private account and
directory shared only with the trusted caller. Other processes with the same
UID and access to the socket can request writes. Keep model code and untrusted
workloads outside that account. The caller checks reviewer authorization,
separation from the submitter and the approved revision. The publisher has no
access to the approval database.

Store administrator settings outside the repository. Replace the example
paths, base SHA, port and target IDs with the test fixture's values.

~~~json
{
  "repo": "local",
  "directory": "/private/fixture/candidates.git",
  "base_commit": "0123456789abcdef0123456789abcdef01234567",
  "path": "tests/test_checkout.py",
  "port": 9443,
  "ca_file": "/private/fixture/test-ca.pem",
  "target": {
    "mode": "simulation",
    "owner": "fixture-owner",
    "repository": "fixture-repository",
    "repository_id": 619,
    "base_branch": "main",
    "app_id": 10,
    "installation_id": 11,
    "bot_account_id": 704
  }
}
~~~

The fixture must accept the synthetic bearer value
`simulation-10-11-704` for these App, installation and bot IDs. Use only a
disposable simulator certificate valid for 127.0.0.1. The process constructs
the HTTPS origin from the loopback address and port, and trusts the supplied
test CA. It ignores system proxy and credential settings.

Create a private 0700 socket directory on a stable path. Use an absolute,
unused socket path of at most 100 bytes. Start the process from the Kora root.

~~~sh
uv run --offline --no-sync python -I -B examples/flaky-test/publisher/publisher.py \
  --simulate --config /private/fixture/publisher.json \
  --socket /private/fixture/run/publisher.sock
~~~

Wait for `ready` before constructing the client. SIGTERM shuts down the
process and removes its socket. A new socket requires a new client.

## Effect order and recovery

Use `kora.standalone.repair_publisher.Publisher.call` with the same approved
source and target throughout. Each connection carries one strict v1 JSON
object in UTF-8 followed by LF and EOF, at most 16 KiB including LF. Invalid
frames and requests close without a reply. The shared models verify the
canonical intent digest and bind the reply to the request nonce.

1. Reserve publication durably. `publish` verifies the pinned local branch,
   parent, one-file diff and replacement. It checks the simulated repository,
   base, empty history and absent head, then creates a
   [blob](https://docs.github.com/en/rest/git/blobs#create-a-blob),
   [tree](https://docs.github.com/en/rest/git/trees#create-a-tree) and
   [commit](https://docs.github.com/en/rest/git/commits#create-a-commit).
   Only the exact local commit can receive a new
   [reference](https://docs.github.com/en/rest/git/refs#create-a-reference).
   The publisher requires a fresh creation response and rereads both refs.
   It never updates or deletes a ref.
2. After a recorded `published` result, reserve draft creation durably.
   `create` rechecks the local evidence, exact existing refs and empty
   [PR history](https://docs.github.com/en/rest/pulls/pulls#list-pull-requests)
   for this head across all bases and states. It submits fixed text once and
   requires the response and history to agree on one open draft, both repo
   IDs, branch names, SHAs, PR number and App bot.
3. Never repeat an attempted write, including after a timeout or restart.
   `lookup` reads repository identity and PR history only. It reports
   `observed` for a single matching draft. Missing, closed, conflicting or
   paginated history leaves the outcome unknown. A lost branch response
   cannot be recovered from a branch name. Stop for operator review.

The caller owns durable uniqueness and sequencing across crashes. This
single-process example additionally remembers up to 1,024 attempted branches,
refuses new branches at capacity and retains lookup access. The fixture must
serialize other writers. The simulated API provides no atomic transaction
across the ref checks and draft creation.
