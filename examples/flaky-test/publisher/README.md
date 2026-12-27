# Publish one approved repair as a draft

This optional process publishes a verified local Git repair after a second
authorized reviewer approves it. The caller supplies a private socket request.
The publisher creates a review branch and one draft for human review in two
separate operations. It never merges. No mode is enabled by default.

Choose exactly one of `--simulate` and `--github`. The flag, configuration,
request target and approved intent must agree on the mode. The local review
commit proves which bytes were checked. Publisher identity comes from a
separate App account.

## Run the self-contained exercise

From the repository root with the installed Kora environment, run

~~~sh
KORA_TEST_DATABASES=sqlite uv run --offline --no-sync pytest -q tests/cli/test_flaky_publisher*.py
~~~

For the complete approval and recovery path, also run

~~~sh
KORA_TEST_DATABASES=sqlite uv run --offline --no-sync pytest -q tests/team_authorization/test_repair_publication.py
~~~

The tests prepare a dedicated bare repository, commit a replacement, issue a
loopback certificate and run a simulated GitHub API. The shared Kora publisher
client connects to the example over a private Unix socket. The tests compare
the requests with real Git object IDs and simulate failed or lost responses,
conflicting history and changes to approval, destination or source. The App
tests generate an ephemeral RSA key and verify signed requests on loopback.
Their transport fixture rejects non-loopback connections. No test needs
GitHub credentials or contacts GitHub.

## Prepare the private process

Give the process a trusted environment with Git on PATH and a dedicated bare
copy containing the local review ref. Use a private account and
directory shared only with the trusted caller. Other processes with the same
UID and access to the socket can request writes. Keep model code and untrusted
workloads outside that account. The caller checks reviewer authorization,
separation from the submitter and the approved revision. The publisher has no
access to the approval database.

Store administrator settings outside the repository. Create a private 0700
socket directory on a stable path. Use an absolute, unused socket path of at
most 100 bytes. Start the process from the installed Kora checkout and wait
for `ready` before constructing the client. SIGTERM shuts down the process
and removes its socket. A new socket requires a new client.

## Simulation

Replace the example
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

~~~sh
uv run --offline --no-sync python -I -B examples/flaky-test/publisher/publisher.py \
  --simulate --config /private/fixture/publisher.json \
  --socket /private/fixture/run/publisher.sock
~~~

## GitHub App

**This mode can write to GitHub.** Use a dedicated GitHub App installed for
the intended repository. Enable contents and pull request write access and
metadata read access. Restrict other writers on the review branches. A push
or draft can trigger repository automation. Review those workflows before
enabling publication.

Use the same local pins and target fields as the simulation example with
these changes.

- Set `target.mode` to `github`. Pin the exact owner and repository spelling,
  numeric repository, App, installation and bot account IDs, and base branch.
- Remove `port` and `ca_file`. Add top-level `client_id` with the App client ID
  and `private_key_file` with an absolute path to its unencrypted RSA PEM.
- Keep the key outside checkouts and bare repositories. Use a private 0700
  directory and an owner-only 0600 regular file with one link and no symlinks.
  The publisher reads at most 16 KiB of key material at startup. Restart to
  rotate it. Never pass key material or tokens in arguments or the environment.

~~~sh
uv run --offline --no-sync python -I -B examples/flaky-test/publisher/publisher.py \
  --github --config /private/publisher/settings.json \
  --socket /private/publisher/run/publisher.sock
~~~

The executable fixes the origin to `https://api.github.com`. Kora's HTTPS
transport uses its bundled CA roots, ignores proxy settings and follows no
redirects. Each operation authenticates the [App and repository installation](https://docs.github.com/en/rest/apps/apps#get-a-repository-installation-for-the-authenticated-app)
and requests a fresh [installation token](https://docs.github.com/en/rest/apps/apps#create-an-installation-access-token-for-an-app)
for the single pinned repository. The publisher checks expiry, exact permissions,
visible repositories and the [bot account](https://docs.github.com/en/rest/users/users#get-a-user)
derived from the App slug before accessing repository data.

| Operation | Contents | Pull requests | Metadata |
| --- | --- | --- | --- |
| `publish` | Write | Read | Read |
| `create` | Read | Write | Read |
| `lookup` | None | Read | Read |

## Connect Team

Follow [the local setup](../VERIFIER.md#prepare-a-commit-for-inbox) through
step 3. Before starting Team, match `repo`, `directory`, `base_commit` and
`path` to the server's repair binding and repository map. For that example
use `checkout`, the absolute path of `$private/checkout.git`, the 40-character
SHA in `base` and `tests/test_checkout.py`. The destination base branch must
already point at that same commit. The tests supply a simulator for the
exercise. The publisher itself does not start a GitHub simulator.

Start the checker and publisher under the trusted server account. Wait for
both sockets before starting the server. Keep `KORA_TEAM_REVIEW_REPOSITORIES`
and `KORA_TEAM_REPAIR`. Add only the publisher's absolute socket path and
exact target to the Team server environment. For the fixture above use

~~~sh
export KORA_TEAM_REPAIR_PUBLISHER=$(jq -ce --arg socket /private/fixture/run/publisher.sock \
  '{socket:$socket,target:.target}' /private/fixture/publisher.json)
~~~

For GitHub substitute the private socket and settings file from the App
example. Check the resulting JSON before starting `kora serve-team`. The
only top-level fields are `socket` and `target`. Keep numeric IDs as integers.
Do not include a URL, token, client ID, key or CA in the Team binding.
Leave this variable unset for local review only.

Start a new pinned run. The launch key stays the same for the same repair
binding. A replay cannot add publication to a prior approval. Keep the
publisher process running and drain reviews and pending actions before
changing settings. Restart Team after replacing either socket.

## Check the result

A different authorized reviewer checks the commit, evidence and destination
in **Commit reviews** before approving the simulation or GitHub draft.
With the run ID in `run`, a Viewer can read the latest record.

~~~sh
kora actions "$run" --namespace default --json
~~~

Compare the approval ID, repository `external_id` and both commit SHAs with the
review. Require `created` or `reconciled`, `confirmed_draft: true` and a number.
Only GitHub mode supplies a pull request URL. A simulator number is local.
Refresh `pending_dispatch` or an in-progress `unknown` by reading again.
For a refusal or unresolved outcome inspect the branch and all PR history.
Do not repeat a write. The installed scheduler has ten seconds per pass for this
run. The publisher can still be working when the server times out.
For an interrupted write, allow one minute from reservation for the scheduler
to close the branch attempt or look up the draft. A refused history check
leaves the draft outcome unknown.

## Effect order and recovery

Use `kora.standalone.repair_publisher.Publisher.call` with the same approved
source and target throughout. Each connection carries one strict v1 JSON
object in UTF-8 followed by LF and EOF, at most 16 KiB including LF. Invalid
frames and requests close without a reply. After the first excess byte the
publisher discards at most another 16 KiB within the original five-second
read deadline. It never processes that frame. A longer stream can be reset.
The shared models verify the
canonical intent digest and bind the reply to the request nonce.

1. Reserve publication durably. `publish` verifies the pinned local branch,
   parent, one-file diff and replacement. It checks the destination repository,
   base, empty history and absent head, then creates a
   [blob](https://docs.github.com/en/rest/git/blobs#create-a-blob),
   [tree](https://docs.github.com/en/rest/git/trees#create-a-tree) and
   [commit](https://docs.github.com/en/rest/git/commits#create-a-commit).
   Only the exact local commit can receive a new
   [reference](https://docs.github.com/en/rest/git/refs#create-a-reference).
   The publisher requires a fresh creation response and rereads both refs.
   It never updates or deletes a ref.
2. After a recorded `published` result, reserve draft creation durably.
   Only the same publisher process can use that publication proof for
   `create`. It rechecks the approved intent, local evidence, exact refs and empty
   [PR history](https://docs.github.com/en/rest/pulls/pulls#list-pull-requests)
   for this head across all bases and states. It submits fixed text once and
   requires the response and history to agree on one open draft, both repo
   IDs, branch names, SHAs, PR number and App bot.
3. Never repeat an attempted write, including after a timeout or restart.
   After authentication, `lookup` reads repository identity and PR history only. It reports
   `observed` for a single matching draft. Missing, closed, conflicting or
   paginated history leaves the outcome unknown. A lost branch response
   cannot be recovered from a branch name. Stop for operator review.

Team stores the reservations and outcomes on the resolved approval wait.
Any other caller must enforce the same sequencing and uniqueness across crashes. This
single-process example additionally remembers up to 1,024 attempted branches,
refuses new branches at capacity and retains lookup access. After a restart
between publication and creation, stop for operator review. Even an existing
head with the correct SHA cannot authorize creation. The ref checks and draft
creation are separate API calls. Keep concurrent writers off these branches.
