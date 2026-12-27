# Repair a practice project with Codex or Pi

The [graph](graph.py) asks an agent to correct a broken function, read a screenshot, follow a repository skill, compile the file, run the test and fetch the title of `https://example.com/`. The answer contains the button label, page title and test status. The code changes stay in a separate local Git worktree and patch.

## Try it on an Apple silicon Mac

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

### Codex

```sh
"$app/bin/python" -I -B tests/plugins/harness/codex/live_coding.py \
  "$clients/codex/0.179.0/codex" "$checks/codex"
```

### Pi

```sh
"$app/bin/python" -I -B tests/plugins/harness/codex/live_coding.py --pi \
  "$clients/pi/1.10.0/pi" "$checks/pi"
```

## Inspect the result

A successful check prints `Verified coding result, local patch and saved usage.` It verifies that the answer includes `Start run` and `Example Domain`, the original checkout and test stayed intact, the skill wrote its marker and the patch applies. It restarts without the project registration and verifies the saved answer and usage again.

List the practice repository and the worktree created for each client you ran.

```sh
for project in "$checks"/*/coding-check-*; do
  git -C "$project" worktree list
done
```

Review the worktree and its adjacent `.patch` file. Keep the checks directory private because it contains service credentials. Remove the practice worktree before deleting its repository. Use a fresh directory for another check.

For your own repository, follow the [coding guide](../../docs/src/content/docs/coding.md) to select a commit and run a graph manually.
