# Live Claude and local Git demo

The [reference graph](../specs/examples/live-claude-local-git.ir.json) asks Claude to write one line to `demo.txt`. Kora publishes the inspected revision to a local bare Git repository. A separate command checks the exact published commit. After the qualified database handoff, the existing HTTPS console shows the command attempt's success from the same run.

The offline procedure exercises the verifier embedded in the graph with real Git and the installed VcsRef parser. The live witness remains pending. On `33f2d40`, deploy and manual start still refuse the graph's two-input bound CLI approval. Ordinary execution also needs the publication and sealed command input deliveries. [#1919 dependency check](https://github.com/realkarych/kora/issues/1919#issuecomment-7202461193)

## Prepare a disposable repository

Use a trusted Linux or macOS environment dedicated to this demo. The `local` runtime is cooperative. Give it a private installation and repository with no ambient service credentials, custom Git hooks or includes. The live installation needs a trusted Git binding for the logical repository, selecting `local_credential_free` with the saved binding identity, revision and scoped local principal. Configure only the dedicated model credential through the ordinary private harness configuration. The graph carries no credentials. [ADR-0016](../../docs/decisions/0016-trusted-execution-and-publication.md) · [Local publication contract](../specs/protocols.md#credential-free-local-publication)

Use Bash from the repository root with Kora installed at the checked revision. The default Python path below comes from the locked development environment. To use the installed runtime's Python, set `KORA_DEMO_PYTHON` to its absolute executable path. Set `KORA_DEMO_GIT` if the installation's trusted Git executable has a different absolute path. Run this block again in a fresh Bash session for the live witness to start with a clean bare repository. The trusted Git binding requires a physical repository path without symlink aliases. [Development setup](../../docs/development.md#tool-setup)

```bash
set -euo pipefail
umask 077
demo_dir=$(mktemp -d "${TMPDIR:-/tmp}/kora-live-demo.XXXXXX")
demo_dir=$(cd -P -- "$demo_dir" && pwd -P)
demo_home="$demo_dir/home"
mkdir "$demo_home"
bare="$demo_dir/demo.git"
seed="$demo_dir/seed"
git_bin=${KORA_DEMO_GIT:-/usr/bin/git}
kora_python=${KORA_DEMO_PYTHON:-$(uv run --no-sync python -c 'import sys; print(sys.executable)')}

demo_git() {
    env -i PATH=/usr/bin:/bin HOME="$demo_home" GIT_CONFIG_NOSYSTEM=1 \
        GIT_CONFIG_GLOBAL=/dev/null "$git_bin" --no-replace-objects "$@"
}

demo_commit() {
    demo_git -C "$1" -c user.name='Kora Demo' -c user.email='demo@example.invalid' \
        -c commit.gpgsign=false commit "${@:2}"
}

demo_git init -q --bare --object-format=sha1 --initial-branch=main --template= "$bare"
demo_git init -q --object-format=sha1 --initial-branch=main --template= "$seed"
printf 'seed\n' > "$seed/demo.txt"
demo_git -C "$seed" add -- demo.txt
demo_commit "$seed" -qm 'Seed the demo repository'
base=$(demo_git -C "$seed" rev-parse --verify 'HEAD^{commit}')
demo_git -C "$seed" push -q -- "$bare" HEAD:refs/heads/main
```

Render the two workspace repository fields with the same logical repository value. This example uses the absolute bare path as that value. Render the agent base SHA and the two absolute verifier tool paths. The command selects `inputs.change` at execution time and has no workspace revision fallback. Validate the complete JSON directly through `GraphDocument`.

```bash
reference=knowledge/specs/examples/live-claude-local-git.ir.json
rendered_ir="$demo_dir/live-claude-local-git.ir.json"
repo="$bare"
"$kora_python" -I - "$reference" "$rendered_ir" "$repo" "$base" "$git_bin" <<'PY'
import hashlib
import json
import sys
from pathlib import Path

from kora.ir import GraphDocument

reference, destination, repo, base, git = sys.argv[1:]
if not Path(sys.executable).is_absolute() or not Path(git).is_absolute():
    raise SystemExit("verifier tool paths must be absolute")
document = json.loads(Path(reference).read_bytes())
agent = document["graph"]["nodes"]["agent"]["config"]
agent["workspace"].update(repo=repo, rev=base)
gate = document["graph"]["nodes"]["gate"]["config"]
gate["workspace"]["repo"] = repo
gate["cmd"][0] = sys.executable
gate["cmd"][4] = git
payload = (json.dumps(document, ensure_ascii=True, indent=2) + "\n").encode("utf-8")
GraphDocument.model_validate_json(payload)
Path(destination).write_bytes(payload)
print("rendered_ir_sha256=" + hashlib.sha256(payload).hexdigest())
PY
```

## Check the exact SHA offline

Run this block in the same session. It creates two distinct commits with the same tree and uses a local push as an independent ref observation. The input files are constructed for this offline procedure with the VcsRef revision-1 model. The offline result covers the verifier, including refusal despite matching marker content. The live witness requires a Kora-produced VcsRef and the real sealed input owner.

```bash
checkout="$demo_dir/checkout"
demo_git clone -q --no-hardlinks -- "$bare" "$checkout"
printf 'kora live demo\n' > "$checkout/demo.txt"
demo_git -C "$checkout" add -- demo.txt
demo_commit "$checkout" -qm 'Write the demo marker'
published=$(demo_git -C "$checkout" rev-parse --verify 'HEAD^{commit}')
demo_commit "$checkout" -qm 'Create another identity for the same tree' --allow-empty
other=$(demo_git -C "$checkout" rev-parse --verify 'HEAD^{commit}')
test "$published" != "$other"
test "$(demo_git -C "$checkout" rev-parse "$published^{tree}")" = \
    "$(demo_git -C "$checkout" rev-parse "$other^{tree}")"
demo_git -C "$checkout" push -q -- "$bare" "$published:refs/heads/offline-check"
test "$(demo_git --git-dir="$bare" rev-parse --verify 'refs/heads/offline-check^{commit}')" = "$published"
demo_git -C "$checkout" merge-base --is-ancestor "$base" "$published"
demo_git -C "$checkout" checkout -q --detach "$published"

"$kora_python" -I - "$rendered_ir" "$demo_dir" "$checkout" "$repo" "$base" "$published" "$other" <<'PY'
import json
import subprocess
import sys
from pathlib import Path

from kora.ir.vcs_ref import canonical_vcs_ref, parse_vcs_ref

rendered, directory, checkout, repo, base, published, other = sys.argv[1:]
document = json.loads(Path(rendered).read_bytes())
command = document["graph"]["nodes"]["gate"]["config"]["cmd"]
for name, sha, expected in (
    ("matching", published, (0, f"verified_commit={published}\n".encode(), b"")),
    ("different", other, (3, b"", b"commit mismatch\n")),
):
    reference = parse_vcs_ref({
        "repo": repo,
        "branch": "offline-check",
        "commit": sha,
        "base_commit": base,
        "changed_paths": ["demo.txt"],
        "diff_stat": "",
        "pushed_by": {
            "provider_instance": "demo.git",
            "stable_id": "offline-check",
            "kind": "local_service",
            "display_name": "Offline verifier fixture",
        },
    })
    input_root = Path(directory) / name
    input_root.mkdir()
    input_path = input_root / "change.json"
    input_path.write_bytes(canonical_vcs_ref(reference))
    if command[-1] != "{input_root}/change.json":
        raise SystemExit("unexpected verifier input argument")
    result = subprocess.run(
        [*command[:-1], str(input_path)], cwd=checkout, env={},
        capture_output=True, check=False, timeout=10,
    )
    if (result.returncode, result.stdout, result.stderr) != expected:
        raise SystemExit(f"{name} SHA verification failed (exit {result.returncode})")
    print(f"{name}: exit {result.returncode}")
print(f"verified_commit={published}")
PY
```

Record the graph revision, installed Python and Git identities, rendered JSON digest and the command's result. Expected results are `matching: exit 0`, `different: exit 3` and `verified_commit=<published SHA>`. The refusal is checked with empty stdout and exactly `commit mismatch` plus one newline on stderr. Dispose of the offline scratch directory after all its commands exit.

## Run once after ordinary execution activation

Use the work item 20 launch and stop procedures for the approved single-host execution profile, with the installed Claude, LocalRuntime and Git binding, the original prepared SQLite installation qualified for that profile, and an authorized personal credential for the graph namespace. Record the installed revision and active producer versions. Confirm installed deploy and trigger admit this bound graph and that trusted publication, accepted VcsRef and AgentSession, sealed command inputs, and CommandResult acceptance and reads are available. If an interface or ownership check is missing, keep the live witness pending with its owner. The `first-claim` staging API has a narrower scope, and the isolated walking skeleton uses an input-free command. [Work item 20](../../docs/implementation-plan.md#6-work-items) · [Installed Scheduler staging](../specs/api-and-agent-surface.md#installed-sqlite-scheduler-staging) · [First-slice contract](../specs/first-slice.md) · [Dependency check](https://github.com/realkarych/kora/issues/1919#issuecomment-7202461193)

In a fresh Bash session, run the disposable repository creation block from a checkout containing the installed live-example compiler revision and its `examples/live-claude-local-git/graph.py`. Prepare the live graph in the private scratch directory. Replace only the four installation literals for the physical bare repository, its seeded commit, the runtime Python invocation and the trusted Git executable. Use absolute paths that fit unescaped Python string literals. [Offline compile-to-deploy comparison](https://github.com/realkarych/kora/issues/1919#issuecomment-7205618627)

```bash
repo="$bare"
graph_source="$demo_dir/graph.py"
compiled_ir="$demo_dir/compiled.ir.json"
"$kora_python" -I - examples/live-claude-local-git/graph.py "$graph_source" "$repo" "$base" "$git_bin" <<'PY'
import re
import sys
from pathlib import Path

source, destination, repo, base, git = sys.argv[1:]
for path in (repo, sys.executable, git):
    if not Path(path).is_absolute() or not path.isprintable() or '"' in path or "\\" in path:
        raise SystemExit("installation paths must be absolute unescaped Python literals")
if re.fullmatch(r"[0-9a-f]{40}", base) is None:
    raise SystemExit("expected a full lowercase Git SHA-1")

literals = {
    '"/operator-owned/demo.git"': repo,
    '"1111111111111111111111111111111111111111"': base,
    '"/operator-owned/bin/python"': sys.executable,
    '"/operator-owned/bin/git"': git,
}
text = Path(source).read_bytes().decode("utf-8")
if any(text.count(literal) != 1 for literal in literals):
    raise SystemExit("expected each installation literal exactly once")
pattern = re.compile("|".join(map(re.escape, literals)))
rendered_source = pattern.sub(lambda match: f'"{literals[match[0]]}"', text)
Path(destination).write_bytes(rendered_source.encode("utf-8"))
PY
kora compile "$graph_source" --format json > "$compiled_ir"
"$kora_python" -I -c '
import hashlib
import sys
from pathlib import Path
print("compiled_ir_sha256=" + hashlib.sha256(Path(sys.argv[1]).read_bytes()).hexdigest())
' "$compiled_ir"
```

Once the ordinary execution installation is ready, use its origin and personal credential through `KORA_URL` and `KORA_TOKEN`. Deploy the saved compiler stdout directly and trigger its exact returned graph version. Require an accepted run for that same version.

```bash
graph=live_claude_local_git
ns=example
kora deploy "$compiled_ir" --json > "$demo_dir/deploy.json"
graph_version=$("$kora_python" -I -c '
import sys
from pathlib import Path
from kora.models.graphs import DeployResponse
print(DeployResponse.model_validate_json(Path(sys.argv[1]).read_bytes()).graph_version_id)
' "$demo_dir/deploy.json")
kora trigger "$graph" --graph-version "$graph_version" --namespace "$ns" --json > "$demo_dir/trigger.json"
run_id=$("$kora_python" -I -c '
import sys
from pathlib import Path
from kora.models.runs import AcceptedRun
run = AcceptedRun.model_validate_json(Path(sys.argv[1]).read_bytes())
if run.graph_version_id != sys.argv[2]:
    raise SystemExit("unexpected run graph version")
print(run.run_id)
' "$demo_dir/trigger.json" "$graph_version")
printf 'graph_version=%s\nrun_id=%s\n' "$graph_version" "$run_id"
```

The installed finite timeline supplies event metadata. The live artifact checks also require the delivered scoped run collection, by-ID metadata, original payload reads, and either immediate lineage or the exact attempt input manifest. From the collection, select the current accepted `agent.change` VcsRef (A) and `gate.result` CommandResult (G) for this namespace and run. For each version, match the by-ID metadata and source descriptor to the selected run, output, producing attempt, exact artifact version and its original payload slot. Then follow the owner-relative `source` reference at the same trusted origin and pin the complete `selection` binding. Before parsing, match the read's selection to that binding, including the owner and representation, require successful response completion, and verify the full byte length and digest. A summary or preview leaves this check incomplete. Keep the live witness pending if a required read is denied, unavailable or incomplete. Keep raw payloads private and retain only selected identities and comparison results. [Selected reads](../specs/bounded-read-projections.md#3-content-descriptors-and-selected-reads) · [Route catalogue](../specs/bounded-read-projections.md#4-normative-route-catalogue)

1. Record A's artifact version, producing attempt, branch and full commit, and compare its repository and base commit to the configured values. With `branch` and `commit` taken from A, verify the precise branch ref, base ancestry, distinct commit, and committed marker bytes.

   ```bash
   test "$(demo_git --git-dir="$bare" rev-parse --verify "refs/heads/$branch^{commit}")" = "$commit"
   test "$commit" != "$base"
   demo_git --git-dir="$bare" merge-base --is-ancestor "$base" "$commit"
   printf 'kora live demo\n' > "$demo_dir/expected-marker"
   demo_git --git-dir="$bare" cat-file blob "$commit:demo.txt" | cmp - "$demo_dir/expected-marker"
   ```

2. Verify that G's producing attempt differs from A's. Require the saved upstream edge `(G, "change", A)` with relation `consumed` or the complete immutable `content=inputs` manifest for G's exact producing attempt in this namespace and run. For the manifest, match its descriptor to G's exact scoped producing attempt and its original inputs slot. Apply the same complete, owner-pinned read checks before parsing. The manifest binding has `name=change`, `source.kind=artifact`, `path=null` and `relation=consumed`. Validate A as a canonical `art_<ULID>` ID and the manifest's `source.artifact_version_id` as a bare canonical ULID. Prefix the manifest value with `art_` and compare the whole ID to A. Require A's exact version even if another version has the same commit or bytes. Require `CommandResult.commit == VcsRef.commit`, `exit_code == 0` and `stop_reason == "completed"`. In `stdout` require EOF, no truncation and `size == observed_bytes == len(expected)`, where `expected` is the UTF-8 encoding of `verified_commit=<commit>` plus one newline. Require strict Base64 decoding of `tail_base64` to equal those exact bytes and verify the saved capture SHA-256 over them. The [command input contract](../specs/data-model.md#command-input-preparation-issue-106) owns the sealed input digest and runtime re-hash. Compare the saved input digest against the canonical accepted VcsRef bytes if the digest is exposed. [CommandResult revision 1](../specs/artifacts/CommandResult.md)
3. Identify the committed `attempt.succeeded` for the gate attempt and run. This is the demo's stopping point. Confirm uniqueness in the settled timeline after the handoff below. Preserve any durable pending approval and holds for the installation's approval lifecycle.

## Check the same run in the browser

Wait for actual release of attempt resources and follow the execution profile's drain and stop order for the Worker, Scheduler and API. Verify settlement of the original native COMMIT and actual release of the database by the execution owners. If execution or cleanup remains unresolved, retain the original owners and stop the handoff. Preserve the original qualified SQLite installation and any durable pending approval and holds. [Approved execution profile](https://github.com/realkarych/kora/blob/94f00b834dc4e43daca89a4b72f187776e97b493/knowledge/specs/live-demo-execution-profile.md#lifecycle-and-remaining-evidence)

Keep the browser check pending until work item 20 and the custody read owner deliver the installed launch and stop procedures. Use that handoff only with independent evidence that the separate serving owner can verify the original native SQLite file's identity, open and read it compatibly, and actually release it. The evidence must cover any checkpoint-capable path the handoff admits. [Qualified console handoff #2028](https://github.com/realkarych/kora/issues/2028)

The ordinary SQLite pre-bind check refuses a database with `custody_frontier`. `KORA_API_CONSOLE=1` selects the console. TLS settings control transport. The delivered handoff supplies qualified database admission. [Observed ordinary refusal](https://github.com/realkarych/kora/issues/2028#issuecomment-7241749506)

Trust the approved local CA separately in the selected Chromium profile. Use one trusted Kora installation on `127.0.0.1` in that profile. Proceed only if every HTTPS listener on that address is trusted, because browser cookies are scoped to the host across ports. Configure the system HTTPS handler so `kora open` opens the sign-in link directly in that profile. Set CLI `KORA_URL` to the qualified reader's exact loopback HTTPS origin and `KORA_CA_BUNDLE` to its approved trust bundle. Verify the certificate chain and the `127.0.0.1` IP identity in both the CLI and browser. [Browser trust and HTTPS handler](https://github.com/realkarych/kora/blob/94f00b834dc4e43daca89a4b72f187776e97b493/docs/development.md#L410-L412)

```bash
kora events "$run_id" --namespace "$ns" --limit 20 --json
kora open "$run_id" --namespace "$ns"
```

Read the settled timeline through `next_cursor=null`, passing each returned cursor to `kora events "$run_id" --namespace "$ns" --limit 20 --cursor "$next_cursor" --json`. Require exactly one `attempt.succeeded` for the gate attempt in this run. In the browser, **Earlier events** replaces the displayed page. Find the exact event ID and match its kind, saved `at` timestamp, full attempt ID, and actor to the authorized CLI row. For a system actor compare kind and component. For other actors compare kind, owner and token ID. The row may also show a node instance ID, and **Observed** is the page's own observation time. Match the namespace and run ID in the page header. A failed page read or a missing matching row leaves the witness pending. Receipt of a bound approval and `run.succeeded` are separate outcomes.

Retain the installed revision, compiler stdout digest, deployed graph version, namespace, run ID, both attempt and artifact version IDs, full verified commit, and matched event identity and attribution. Keep login URLs, codes, cookies, credentials, prompt text, transcripts, and raw artifact payloads out of the evidence. Sign out and stop the console through the delivered procedure. Verify actual release of the console's native reader and resolve outstanding approval and resource ownership through the installation lifecycle before disposing of its private files.
