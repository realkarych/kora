# Check a local coding patch

## Verify a private patch offline

Two operators can [check the same patch](verify_patch.py) from any Personal or local Team coding attempt. For example, a freight company can check an update to its rate table and binary zone index before reviewing the change. This works independently of the [practice project](#repair-a-practice-project-with-codex-or-pi) below.

**Both operators** need a separate, trusted, complete local clone of the intended project with `HEAD` already at the pinned commit. Use one clone per operator with its own `.git` directory. Leave the original project and agent worktree alone. Do not reset or switch either checkout to run this check. Use absolute paths without symlinks and keep the copies and private files stable during the check.

From the worker's normal run result or events, identify the successful coding step and its full `att_` ID. Confirm the project and full lowercase commit ID against the graph and registration, especially after retries. Agree on these values privately. Run the commands from a trusted Kora source tree using its matching installed Python environment. Replace the example values on each machine.

```sh
app="$HOME/.local/share/kora/app"
attempt=att_ID
rev=FULL_COMMIT_ID
review_repo="$HOME/review/freight"
```

**Worker operator.** Locate the directory containing `kora-<ID>.patch` using the original checkout name, without the `att_` prefix in the filename. For Personal, use the root below. For Team, use `root="$HOME/src/worktrees"`. The checker requires a directory owned by you with mode 0700 and a regular, single-link file owned by you with mode 0600, at most 8 MiB.

```sh
root="${KORA_WORKTREES_DIR:-${KORA_STATE_DIR:-$HOME/.local/share/kora/personal}/worktrees}"
patch_dir="$root/freight"
"$app/bin/python" -I -B examples/local-coding/verify_patch.py inspect \
  "$attempt" "$rev" "$review_repo" "$patch_dir"
```

If sharing is authorized, hand over only that file, unchanged and with the same name, through your approved private channel. Never send the worktree, service state or credentials. Communicate the printed SHA-256 and tree ID separately over a trusted channel along with the agreed attempt, project and commit. Keep these values private too.

On Team with [patch storage enabled](../../deploy/team-server/README.md#share-git-patches-with-teammates), a Viewer with transcript access can also download the file from Kora. From the private receiving directory, run `kora patches run_ID --namespace default --attempt "$attempt" --output "kora-${attempt#att_}.patch"` using the matching run ID. Verify the project, pinned revision and digest before using the file.

**Receiving operator.** Place the file in a private directory outside the clone with the permissions above. Use the worker operator's SHA-256, copied independently of the file.

```sh
patch_dir="$HOME/review/incoming"
sha256=EXPECTED_SHA256
"$app/bin/python" -I -B examples/local-coding/verify_patch.py verify \
  "$attempt" "$rev" "$review_repo" "$patch_dir" "$sha256"
```

Compare the status, SHA-256 and Git tree ID on both machines. Stop on any error or mismatch. `Empty patch, no changes` reports the original tree. `Patch applies` means Git could apply the bytes to the pinned tree. A matching digest establishes byte equality only. The operators establish provenance. Review the diff and run project tests separately.

Git runs offline with a 30-second budget. The checker uses a temporary private index and object store beside the patch, ignores staged and unstaged edits, and leaves both clones unchanged. It never transfers, publishes or executes the patch. Kora keeps the original patch on the worker. Handle both copies according to your private retention policy.

## Repair a practice project with Codex or Pi

The [graph](graph.py) asks an agent to correct a broken function, read a screenshot, follow a repository skill, compile the file, run the test and fetch the title of `https://example.com/`. The answer contains the button label, page title and test status. The code changes stay in a separate local Git worktree and patch.

### Try it on an Apple silicon Mac

This example runs real commands and uses a signed-in subscription and network access. A worktree shares repository metadata and provides no security isolation. Read the [trust limits](../../docs/src/content/docs/coding.md) and [install Kora and your chosen client](../../docs/src/content/docs/install.md) first. Use a Kora installation built from the same source revision as this example.

From the Kora source root, set up a private directory. Change `app` if you installed Kora elsewhere.

```sh
umask 077
clients="$HOME/.local/share/kora"
app="$clients/app"
checks=$(mktemp -d "$HOME/kora-checks.XXXXXXXX")
printf '%s\n' "$checks"
```

Choose one client. The [example runner](../../tests/plugins/harness/codex/live_coding.py) creates a new practice repository containing the screenshot, skill and broken code. It inserts the actual commit ID into a copy of the graph and runs a private service for the check.

#### Codex

```sh
"$app/bin/python" -I -B tests/plugins/harness/codex/live_coding.py \
  "$clients/codex/0.179.0/codex" "$checks/codex"
```

#### Pi

```sh
"$app/bin/python" -I -B tests/plugins/harness/codex/live_coding.py --pi \
  "$clients/pi/1.10.0/pi" "$checks/pi"
```

### Inspect the result

A successful check prints `Verified coding result, local patch and saved usage.` It verifies that the answer includes `Start run` and `Example Domain`, the original checkout and test stayed intact, the skill wrote its marker and the patch applies. It restarts without the project registration and verifies the saved answer and usage again.

List the practice repository and the worktree created for each client you ran.

```sh
for project in "$checks"/*/coding-check-*; do
  git -C "$project" worktree list
done
```

Review the worktree and its adjacent `.patch` file. Keep the checks directory private because it contains service credentials. Remove the practice worktree before deleting its repository. Use a fresh directory for another check.

For your own repository, follow the [coding guide](../../docs/src/content/docs/coding.md) to select a commit and run a graph manually.
