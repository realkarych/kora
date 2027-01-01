# Development and verification

## Local checks

Start from [the compiler example](graph.md#try-the-compiler). For development use the pinned [Python version](../.python-version), [Node version](../web/.node-version), pnpm version in the [web manifest](../web/package.json) and the checked-in lockfiles. Select dependencies for the component you are changing. From the repository root, these commands exercise the documentation readers and Python checks with the development environment installed.

```sh
uv sync --locked --all-extras --group build
uv run --no-sync ruff check --ignore-noqa .
uv run --no-sync ruff format --check .
uv run --no-sync pyright
uv run --no-sync pytest tests/architecture/test_import_layers.py tests/architecture/test_editorial_scope.py \
  tests/cel/test_cel_cost_regression.py tests/plugins/policy/test_tool_policy_layers.py \
  tests/ir/test_ir_schema_generation.py
```

The three CI jobs that run Pyright set the Node.js old space limit to 6,144 MiB for that command so Pyright can retain type information across the full project. To reproduce that check locally, run `NODE_OPTIONS=--max-old-space-size=6144 uv run --no-sync pyright`.

Before pushing a large test change, check the projected lane counts and largest child against the checked-in timings. This collects both database selections using the CI planner in your development environment. Platform-specific execution and verification still run in CI.

```sh
RUNNER_TEMP="${TMPDIR:-/tmp}" GITHUB_OUTPUT=/dev/null bash scripts/ci/scaffold_lane.sh plan
```

Read the budget as the sum of the remaining child targets in that environment. It is an estimate of available work. It cannot guarantee that the groups will fit or predict a job's elapsed time. The summary includes the number of tests without a recorded module and the rate assigned to each. A local collection can differ from the runner's collection.

For the web app use `pnpm --dir web install --frozen-lockfile`, then the `lint`, `typecheck` and `build` scripts. Use the [CI workflow](../.github/workflows/ci.yml) for browser dependencies, host fixtures, database services, the exact environment of each platform and the jobs required on the final revision.

The [PostgreSQL fixture](../tests/support/databases.py) pulls the official image from Docker Hub locally and from the Google cache at `mirror.gcr.io` in GitHub Actions. Both use the same pinned SHA-256 digest. A failed pull fails the job.

### User documentation

The [root README](../README.md) links separately to the [overview](https://realkarych.github.io/kora/) and the [CI tutorial](https://realkarych.github.io/kora/ci-tutorial/). The English and Russian index pages introduce Kora and offer a browser example, installation and shortcuts to saved work. The four lessons cover compilation, an optional live run, checking the evidence and learning from a rejected fix. [Lesson one](../docs/src/content/docs/ci-tutorial.md) and its [translation](../docs/src/content/docs/ru/ci-tutorial.md) use the [same graph](../examples/ci-decision/graph.py) for the download at `/kora/graph.py` and code preview. The tutorial links to the latest CLI release. The offline lessons identify the specific source archive used for their examples. The recorded path needs no service or model. Worked CLI examples sit beside the [feedback](../examples/feedback/README.md) and [weekly report](../examples/weekly-report/README.md) graphs.

The guide uses Astro Starlight for static HTML, localized navigation and Pagefind search. Its [package](../docs/package.json) uses the same Node and pnpm versions as the console and has its own lockfile. The [overrides](../docs/pnpm-workspace.yaml) keep Starlight's MDX dependency compatible with its Markdown processor and select patched selector packages for SVG processing.

Edit the [English pages](../docs/src/content/docs) and the matching files in [ru](../docs/src/content/docs/ru). Use the same examples and relative Markdown links such as `./install.md` in both languages. The [site configuration](../docs/astro.config.mjs) turns these links into routes under `/kora/`. It reuses the console's logos, fonts, font license and favicon. For screenshots use the built console and [browser fixtures](../web/tests/browser) with synthetic data. Capture the same view in both themes under [screens](../docs/public/screens) and link the `-light.png` file in Markdown. The site selects the matching image for each theme.

The documentation check matches each language link to the same article and compares the copy button text with the original code blocks. In the preview, check both languages on narrow and wide screens, especially around the sidebar breakpoints at 800 and 1152 CSS pixels. The menu shows the current language. Inline identifiers stay intact and narrow tables group their values by row, with labels for multiple fields. Try copying a wrapped example.

The site check verifies the localized logo, lesson breadcrumbs, in-article overview shortcuts and downloaded graph bytes. Follow the old `#check-the-result` and `#как-понять-что-всё-получилось` bookmarks from each root to lesson one. At 320–390, 800 and 1152 pixels, check the return links and keyboard access in both themes. Compare the one-second, three-second and missing updates with the recorded proposals. Switch the rule from original to reviewed. The same sleep must change from accepted to rejected before testing the edit.

For the CI tutorial, download `graph.py` into an empty directory and compare its bytes with the source. Compile it with the published CLI. Try both the manual steps and the copyable tasks without sending them to an agent. Check the three logs, the recorded result and the separate live instructions. Compare the five timing choices with the [offline checker](../examples/flaky-test/README.md#compare-the-two-edits), including the missing update. Check the fourth sanitized input and the independent [handoff](../docs/src/content/docs/examples.md#hand-off-the-decision-graph). Reproduce the [release decision](../docs/src/content/docs/improve.md) with the offline comparison. Both versions score 1/3 with one fix and one regression. The site must not launch commands or send prompts.

Add typographic spaces only after Starlight generates heading IDs so bookmarks keep working, and place an empty `<span id="old-id"></span>` at the start of a retitled heading to preserve old fragments.

The documentation check compares the [Russian search messages](../docs/src/content/i18n/ru.json) with the Pagefind labels in every built Russian page. In the preview, searching for `Homebrew` shows a localized result count and links to the installation guide.

From the root with the development environment installed, run the following commands and open `http://localhost:4321/kora/`.

```sh
pnpm --dir docs install --frozen-lockfile
pnpm --dir docs run build
uv run --no-sync python -m scripts.ci.check_docs
uv run --no-sync pytest tests/api/test_docs_tutorials.py
pnpm --dir docs run preview
```

The [documentation workflow](../.github/workflows/pages.yml) checks translations, compiles complete graph examples, validates local links and checks both search indexes. The [tutorial tests](../tests/api/test_docs_tutorials.py) exercise the published commands with a local service and recorded agent replies. Pull requests build with read-only permissions. Publication runs on `master` share a queue from build through deployment, so a slow build cannot overtake a newer publication. After a site change reaches `master`, a separate job publishes only `docs/dist` using GitHub Pages. Keep the Pages source set to GitHub Actions and the `github-pages` environment restricted to the `master` branch. Only the deployment job has `pages: write` and `id-token: write`. To republish the current documentation, run **Documentation** manually on `master`.

The guide reserves `/apt/` for signed Debian packages. The [Pages build](../scripts/release/pages.sh) publishes the guide alone until the first stable release. A pre-release can already have a tag while its packages are building. After owner approval the [publisher](../.github/workflows/publish.yml) signs the indexes, uploads the key and packages to the release, pushes signed metadata to `gh-pages` and dispatches **Documentation** on `master`. The documentation workflow has no signing key. It matches the public key to the latest stable release, verifies both signatures, downloads both architectures and [checks every index and package](../scripts/release/apt_release.py) against the signed metadata before uploading one site. A missing metadata branch after a stable release or a failed check leaves the previous site in place.

### Migration contention

Run `uv run --no-sync pytest tests/db/test_shared_migration.py tests/db/test_postgres_migration_settings.py tests/db/test_transactions.py` against both local databases. Check cancellation and reopen, an incomplete upgrade, and simultaneous PostgreSQL readers and writers. Queue an exclusive request behind both, observe it in the server lock table and verify immediate refusal of new work both before and after the exclusive grant.

### Personal video inputs

Run `uv run --no-sync pytest tests/cli/test_video_modes.py tests/plugins/harness/test_video.py tests/plugins/harness/codex/test_native_video.py tests/plugins/harness/codex/test_app_server_session.py tests/api/test_infra_graphs_e2e.py`. The recorded clients check image bytes, timestamp labels, native registration, tool responses and cancellation during inspection. After successful inspection, have the peer read `turn/start` and withhold its reply. Cancel the run and check process exit, recorded closure, removal of staged files and reuse of the same worker slot. If the reply is already available, verify the normal interrupt exchange and confirmed usage. The tests exercise the direct string path contract offline. For the [Codex 0.180.0 file parameter declaration](trust.md#personal-video-authorization), require refusal before the first tool call. These tests need no account or model.

For a local decoder check, put trusted `ffprobe` and `ffmpeg` on the service PATH. Use synthetic landscape and portrait clips outside Git. Compare measured labels and digests from two extractions with identical source bytes and tool builds. Check refusal for an incorrect header, an audio-only file and a midstream resolution change. A live profile or model check needs separate authorization.

### Personal Claude Code

On Apple silicon, run `kora install-agent claude`. The [installer](../src/kora/cli/install_agent.py) downloads the native [Claude Code 2.1.302 executable](https://downloads.claude.ai/claude-code-releases/2.1.302/darwin-arm64/claude) directly. Compare the size (267956720 bytes) and SHA-256 (`5262ce9de86243fed0d21edc39b271555d56780d0112e2b194439fe1c6662d37`) with the `darwin-arm64` entry in [Anthropic’s manifest](https://downloads.claude.ai/claude-code-releases/2.1.302/manifest.json). The [offline installer tests](../tests/cli/test_distribution.py) exercise repeated installation, corrupted downloads and unexpected redirects.

```sh
claude="$HOME/.local/share/kora/claude/2.1.302/claude"
"$claude" auth login
kora setup --claude
kora doctor --personal --claude
```

Sign in separately. Setup and doctor check discovery and the service without testing the login. To override discovery, use `--claude /absolute/path/to/claude` or `KORA_PERSONAL_CLAUDE`. The service uses `claude-sonnet-5-5` with [trusted local tools](trust.md#trusted-personal-coding).

The [offline process checks](../tests/plugins/harness/claude/test_personal.py) drive a gated CLI peer through completion, malformed streams and cancellation. The [coding scenario](../tests/api/test_coding_scenario.py) checks the worktree and saved patch. The [trace checks](../tests/api/test_attempt_trace_capture_api.py) cover separate rejected and successful attempts.

Each of the following live checks requires explicit permission and spends subscription usage. Choose only the authorized check. For a single read-only classification, use the [standalone check](../tests/plugins/harness/claude/live_claude.py) from the source root. It verifies the four synthetic messages, distinct customer counts, session and usage. For the running service, `kora demo --run --claude` checks feedback through the installed graph.

```sh
uv run --no-sync python -m tests.plugins.harness.claude.live_claude "$claude"
```

For the [installed feedback and weekly report checks](#run-the-feedback-graph-on-a-mac), use a private installation at `$app` and fresh state directories. Each checks results and subscription usage across a restart.

```sh
checks=$(mktemp -d "$HOME/kora-claude.XXXXXXXX")
"$app/bin/python" -I tests/plugins/harness/codex/live_graph.py --claude "$claude" "$checks/feedback"
"$app/bin/python" -I tests/plugins/harness/codex/live_report.py --claude "$claude" "$checks/weekly"
```

### Claude Code in the installed local runner

Run the [local launcher tests](../tests/plugins/runtime/local/test_claude_runtime_launcher.py) with the wheel and its Claude extra installed. They use the Claude Agent SDK, a recorded CLI peer and a disposable file credential. The peer checks the rendered prompt by digest. The tests compare the live observation with the saved result after supervisor exit, then release the attempt. The adapter [refuses](../tests/plugins/harness/claude/test_adapter.py) a foreign harness, incompatible version or resume handle before launch. [Cancellation checks](../tests/plugins/harness/claude/test_session_lifecycle.py) exercise the SDK separately. These checks make no calls to Anthropic.

### Pi in the installed local runner

Use the [offline materializer](../scripts/release/materialize_pi_installation.py) with an ordinary archive and the independently approved archive and manifest digests for this bridge revision. In the state root's `runner.json` (`kora.runner/1`), configure `harness.pi.installation` with `platform` (`darwin-arm64` or `linux-x64`), the absolute materialized `root` and `manifest_sha256`. Set `harness.pi.credentials.ANTHROPIC_API_KEY` to a reference such as `secret://file/ANTHROPIC_PI`. The file provider must allow that name for `local-runner`. Configure the `allow_deny` policy. Keep any Claude Code reference separate.

Run `kora doctor --state-root "$state_root" --json` against a prepared database. The Pi check verifies the pinned manifest, complete directory, Node executable and SDK metadata without reading the key or starting the SDK. A passing check does not establish provider availability. Production uses only `claude-sonnet-5-5` over Anthropic Messages at `https://api.anthropic.com`. The bridge accepts at most five tool calls and six model responses per session. Valid stream progress refreshes the stall timer without spending an event or moving the deadline.

For offline qualification use the [pinned staging script](../scripts/ci/setup_pi_sdk_witness.sh) and its exported variables with the installed wheel. Run the [native launch tests](../tests/plugins/runtime/local/test_pi_native_launch.py) including `-k ordinary_installed`, the [tool tests](../tests/plugins/runtime/local/test_pi_native_tools.py) and the [installed suite](../tests/plugins/runtime/local/test_pi_installed_suite.py). The qualification entry point enrolls the submitting process on a one-use local connection. The supervisor verifies the peer and binds its challenge to the registration, workload, deployment and cutoff. Only this test composition supplies model replies. It uses a disposable file credential and no external model traffic. Check the sealed result after supervisor exit and verify release on success, refusal and cancellation. A test kit supplies no signed release evidence or live compatibility result.

At admission the [Pi verifier](../src/kora/plugins/harness/pi/installation.py) opens each regular file and checks its digest against the manifest. Later checks walk the complete tree again under the same deadline. They check each file from its open parent directory without following links, comparing its device, inode, mode, owner, link count, size and both modification and status change times with the original record. Directory checks still bracket each descent. The MCP peer has a separate digest check before launch.

The [installed sequence](../tests/plugins/runtime/local/test_pi_installed_sequence.py) exercises two real SDK sessions and waits for the conformance process to exit within the original 55 seconds. Each subsequent harness case launches its own child script with the installed Python interpreter in isolated mode, without loading site packages. Verify the child's identity, workspace, placement access, policy effects and cleanup.

### Codex with a ChatGPT subscription

On an Apple silicon Mac with the development environment installed, sign in to Codex with ChatGPT in the default profile. Use the `codex-aarch64-apple-darwin` executable from the [Codex 0.179.0 release](https://github.com/openai/codex/releases/tag/rust-v0.179.0). The [agent installer](../src/kora/cli/install_agent.py) used by [the guide](../docs/src/content/docs/install.md) verifies the pinned size and SHA-256 of both the archive and the extracted executable. Run this opt-in check from the repository root. It sends four fixed synthetic messages and consumes subscription usage.

```sh
uv run --no-sync python -m tests.plugins.harness.codex.live_chatgpt /path/to/codex-aarch64-apple-darwin
```

The [check](../tests/plugins/harness/codex/live_chatgpt.py) verifies a private copy of the binary, starts it in an empty temporary workspace and uses the existing personal Codex profile, including its user-level instructions. It requires ChatGPT authentication, disabled MCP servers and an ephemeral read-only thread without execution environments. It checks each message ID and topic, counts two distinct customers for delivery and one for billing, and prints JSON after shutdown. Missing token counts remain unknown. No API price is inferred.

This exercises one native session outside CI. Use the installed check below for graph execution. The [wire tests](../tests/plugins/harness/codex/test_chatgpt.py) run without credentials or a model.

On macOS with Codex 0.180.0, the [offline plugin check](../tests/plugins/harness/codex/installed_plugin.py) starts an app server in a temporary profile with network access blocked. It sends no turn. A local plugin command must create a marker in the control run, even after its marketplace changes or disappears. With MCP off or the plugin server ungranted, expect a disabled registration for the installed plugin, no registration for a missing marketplace and refusal before thread startup for a changed server list. The marker must remain absent after shutdown in every protected case. The same module starts an [isolated thread](trust.md#isolated-codex-turns) with local instructions, a configured MCP server and an installed plugin in the temporary profile. Expect no instruction sources, an empty thread inventory and no marker. The [wire tests](../tests/plugins/harness/codex/test_isolated_thread.py) check the turn request and refusal paths offline.

```sh
KORA_TEST_CODEX_PLUGIN="$(command -v codex)" uv run --offline --no-sync pytest -q tests/plugins/harness/codex/installed_plugin.py
```

### Pi with a ChatGPT subscription

On an Apple silicon Mac, download `pi-darwin-arm64.tar.gz` from the [Pi 1.10.0 release](https://github.com/earendil-works/pi/releases/tag/v1.10.0). Verify and extract it in a new directory. The personal service also accepts other compatible builds, wrappers and symlinks.

```sh
set -eu
archive=pi-darwin-arm64.tar.gz
echo "f62b267c3f5a47b5cf2c560f883b599f530be1729e5a33b4df4769e9b32b1f8f  $archive" | shasum -a 256 -c -
tar -xzf "$archive"
target="$HOME/.local/share/kora/pi/1.10.0"
mkdir -p -m 700 "$target"
install -m 500 pi/pi "$target/pi"
"$target/pi" auth login openai-codex
"$target/pi" auth check --provider openai-codex --no-refresh --json
```

Expect `ready` and `authType` equal to `oauth`. Pi owns the sign-in and refresh. For this subscription exercise, select `openai-codex` in Pi. The [personal worker](trust.md#installed-execution) accepts other providers and uses Pi’s default model unless the node selects one. Use `kora up --pi` with the path above or set `KORA_PERSONAL_PI` to the absolute native executable. Use `harness=Harness.PI` for each Pi agent. Keep personal subscription runs separate from the [SDK bridge](#pi-in-the-installed-local-runner) and team API keys.

From the checkout, run the same installed checks as for Codex with a fresh state directory for each. They consume subscription usage. The feedback check classifies two batches. The weekly check runs the installed report twice. Both compare saved results and usage across a service restart.

```sh
base="$HOME/.local/share/kora"
pi="$base/pi/1.10.0/pi"
scripts/install_personal.sh "$base/pi-app"
"$base/pi-app/bin/python" -I tests/plugins/harness/codex/live_graph.py --pi "$pi" "$base/pi-feedback"
"$base/pi-app/bin/python" -I tests/plugins/harness/codex/live_report.py --pi "$pi" "$base/pi-weekly"
```

### Run the feedback graph on a Mac

From a trusted checkout use the versions above, the [pinned Codex executable](#codex-with-a-chatgpt-subscription) and a ChatGPT sign-in. Choose a new private installation and state directory. The [live check](../tests/plugins/harness/codex/live_graph.py) spends subscription usage on two synthetic batches. It compiles and deploys once, triggers twice, verifies the classifications, stops the server, then compares both saved results and usage after restart.

Building the wheel inside `scripts/install_personal.sh` requires Node 24 and `pnpm` on `PATH` matching the pinned [Node version](../web/.node-version) and [web manifest](../web/package.json). When building without network access from a populated local `pnpm` store, set `KORA_BUILD_OFFLINE=1` so the build hook runs `pnpm --dir web install --frozen-lockfile --offline`.

Exercise discovery with the [offline first-use tests](../tests/cli/test_first_use.py). A symlinked wrapper answers the demo with a different Claude version, a user plugin and a custom model. Check that setup and doctor never run the selected executable. The release versions in live qualification instructions identify the tested fixtures. They do not restrict personal runtime discovery.

`kora doctor --state-root` is strictly for local-runner state roots containing `runner.json` (used with `KORA_DATABASE_URL`). Personal `kora api` `.kora-data` directories intentionally omit `runner.json` and reject `KORA_DATABASE_URL`, so `kora doctor --state-root` does not apply to them.

```sh
base="$HOME/.local/share/kora"
codex=/absolute/path/to/codex-aarch64-apple-darwin
scripts/install_personal.sh "$base/app"
"$base/app/bin/python" -I tests/plugins/harness/codex/live_graph.py "$codex" "$base/feedback"
```

To run the [weekly report check](../tests/plugins/harness/codex/live_report.py), use the same installation with a fresh state directory. It spends subscription usage on two runs of 32 synthetic messages each. The second run swaps the topics while keeping the IDs. The check verifies both completed attempts, the ranked counts, message IDs and usage after restart.

```sh
"$base/app/bin/python" -I tests/plugins/harness/codex/live_report.py "$codex" "$base/weekly"
```

The [offline report test](../tests/api/test_report_scenario.py) uses a recorded agent and the real Python command. It covers an invented ID, changed inputs, lost content and an invalid topic. Use `$base/weekly` in place of `$base/feedback` below for this graph.

For the [two-agent comparison](graph.md#compare-two-independent-answers), run the following from the checkout with a fresh installation. The additional test packages leave the installed wheel in place.

```sh
base=$(mktemp -d)
scripts/install_personal.sh "$base/app"
UV_PROJECT_ENVIRONMENT="$base/app" uv sync --locked --all-extras --no-install-project --inexact --link-mode copy
"$base/app/bin/python" -I -B -m pytest -q tests/cli/test_compile_comparison.py tests/api/test_compare_matches.py
```

The [offline test](../tests/api/test_compare_matches.py) drives the personal API in process. With two slots, the test waits for both claims and staggers the initial heartbeats. Two local peers then acknowledge their requests in separate processes before either may reply. Release them in each order and check that the first answer alone cannot create a command attempt or result. Reverse the input key order in one deployment. Verify the installed command, named versions, replay, cost and saved result after restart. Swapping versions must block reads. Stopping both peers must retire both grants without starting a report.

With one slot, check failure and capacity reuse. Hold it with another graph until both agents are waiting, then release it and verify that the comparison finishes. Restart the worker in another process between agents and repeat with a missing first summary. The second case requires a no-runner-started receipt. These tests use no subscription and provide no evidence of live provider concurrency.

For the [request matcher](graph.md#choose-a-report-from-a-typed-answer), run `uv run --no-sync pytest tests/cli/test_compile_branch.py tests/api/test_report_scenario.py tests/engine/test_branch_selection.py`. The offline service test uses recorded replies and the real installed command. It checks both routes and rejects incompatible replies. After reopening the database, it compares the cost API's attempt IDs and token totals with the saved run and verifies that a changed selection blocks result reads. The engine tests exercise selection and error handling on SQLite and PostgreSQL.

The check leaves the service stopped. Keep the private `credentials` file and `.kora-data` together. To resume, run the following in a foreground terminal. The opt-in applies to every eligible graph submitted to this instance.

```sh
cd "$base/feedback"
KORA_PERSONAL_CODEX="$codex" "$base/app/bin/kora" api --port 8000
```

In another terminal set `base` as above. Use the run ID printed by the check.

```sh
cd "$base/feedback"
export KORA_URL=http://127.0.0.1:8000 KORA_NAMESPACE=default
export KORA_TOKEN="$(sed -n 's/^KORA_TOKEN=//p' credentials)"
"$base/app/bin/kora" result run_ID --json
```

On each start the [personal worker](../src/kora/standalone/personal_service.py) requires the `kora api` process to lead its process group (PID = PGID). A supervisor can start the executable in a new process group or session without a terminal. A wrapper that already leads the group can use `exec` to preserve that identity. Kora checks group leadership and locks `.kora-data` before preparing the database.

On a fresh manual start Kora writes its two initial access tokens to stdout once. Redirect stdout to a new private file. Kora refuses first issuance if stdout is closed, read-only or directed to the null device. Retry with a writable destination that keeps the tokens. Once issuance commits, a write failure cannot be recovered by restarting. Later starts work with stdout closed or redirected to `/dev/null` and never issue the tokens again.

Use the [offline worker scenario](../tests/api/test_local_scenario.py) and [installed startup tests](../tests/api/test_standalone_startup.py) in CI. They cover separate run inputs, an invalid topic, an interrupted turn, competing starts and restart behavior without accessing a user profile.

### Verify local coding on a Mac

Run the [coding walkthrough](../docs/src/content/docs/coding.md) only with a trusted project and account. The following opt-in checks use real subscription calls, local shell commands, Git and public web access. Use a fresh directory for each check and a private installed wheel. From the Kora source root, point `app` at that installation. Install the selected client with `kora install-agent claude`, `kora install-agent codex` or `kora install-agent pi`, then sign in separately. Run only the corresponding check. The Codex installer also supplies the required host executable. No server MCP access is requested by these graphs.

```sh
umask 077
checks=$(mktemp -d "$HOME/kora-checks.XXXXXXXX")
clients="$HOME/.local/share/kora"
"$app/bin/python" -I -B tests/plugins/harness/codex/live_coding.py --claude \
  "$clients/claude/2.1.302/claude" "$checks/claude"
"$app/bin/python" -I -B tests/plugins/harness/codex/live_coding.py \
  "$clients/codex/0.179.0/codex" "$checks/codex"
"$app/bin/python" -I -B tests/plugins/harness/codex/live_coding.py --pi \
  "$clients/pi/1.10.0/pi" "$checks/pi"
```

Each check creates a synthetic Git project, pins its commit in the [repair example](../examples/local-coding/graph.py), compiles and deploys the graph and starts its exact release. The answer must identify the screenshot's button and the title of `https://example.com/`. Check the source stayed unchanged, the agent fixed the calculation, the original test remains intact, the skill produced its marker and the patch passes `git apply --check`. A restart without the project registration must return the same result and subscription usage. The fixture directories contain private service credentials. Retain them privately or remove them after reviewing and removing the corresponding worktrees.

For deterministic checks, use `uv run --no-sync pytest tests/cli/test_compile_coding.py tests/engine/test_coding_session.py tests/plugins/vcs/test_personal_worktree.py tests/plugins/harness/test_coding_media.py tests/plugins/harness/claude/test_{personal,live_claude}.py tests/plugins/harness/{codex,pi}/test_coding.py tests/plugins/harness/pi/test_coding_stream.py tests/api/test_coding_{scenario,clients}.py` in a shell with brace expansion. These checks never require real provider access.

### Create a personal graph through MCP

For an offline rehearsal, run `uv run --offline --no-sync python -I -m pytest -q tests/api/test_personal_authoring.py` in the development environment. The [test](../tests/api/test_personal_authoring.py) writes a new Python graph, uses two stdio processes against the personal service on loopback, corrects a rejected input with the same idempotency key and checks the prompt sent to a local Codex peer. It reopens SQLite and checks the saved answer and usage. The source and model reply are fixtures. Live authoring and execution on a clean Mac remain separate checks.

For the live exercise on Apple silicon, use the [installation above](#run-the-feedback-graph-on-a-mac) and a ChatGPT sign-in. On a fresh checkout run only the installation command with the same `base`. Set `codex` to the path of your trusted executable. The authoring client may incur its own charges. Starting a graph uses your subscription.

In an interactive operator terminal with job control enabled, start a new instance once. Keep its state, credentials and logs outside the author's workspace. Run the entire parenthesized block in the foreground. The worker must lead its process group. Wait for `api.serving_bound` in the private log before connecting.

```sh
(
  set -euC
  umask 077
  mkdir -m 700 "$base/personal"
  cd "$base/personal"
  KORA_PERSONAL_CODEX="$codex" exec "$base/app/bin/kora" api --port 8000 >credentials 2>service.log
)
```

Kora can issue its tokens before the port opens. If startup fails, keep the private directory and use the restart command below after resolving the failure. Check `credentials` and each restart's `output` in order, including failed attempts. Use the file containing both tokens and protect it like `credentials`. Later starts leave their output empty.

Configure a trusted local MCP client to launch the installed `kora` executable twice in a separate workspace, with arguments `mcp --server authoring` and `mcp --server operating`. In each server's protected environment set `KORA_URL=http://127.0.0.1:8000` and supply only the `KORA_MCP_TOKEN` value from the private credentials file. Keep `KORA_TOKEN` with the operator. Restrict the external agent's file access to the workspace. Keep credentials, the state path and logs out of its context and tool arguments. The two servers share the same personal grant. The Codex step inside the worker runs with MCP disabled.

1. Ask the external agent to write a [single Codex step](graph.md#author-compile-release) named `assign` in a graph called `route_issue` in `default`. Require a nonempty string `issue`. Route guide errors to `docs` and software defects to `engineering` in the output field `owner`. Review the source.
2. Use `kora_compile` with the local path and `format=json`. Save the successful `structuredContent` as JSON. Pass its file path to `kora_deploy`. Call `kora_launchable_graphs` with `namespace=default` and `graph=route_issue`. Check the input schema and match the graph version ID to the deployment receipt.
3. Use `kora_trigger` with that `graph_version`, namespace, graph, a fresh idempotency key and `params={"issue":"The setup guide links to a missing page."}`. Follow `kora_runs` with `mode=events`, namespace and run ID until `run.succeeded` or failure. Check that `kora_result` for that run reports the pinned version, step `assign` and output `{"owner":"docs"}`.
4. Stop the service. In the operator terminal, restart it with the personal worker enabled again. Keep `credentials` and `.kora-data` intact.

   ```sh
   (
     set -euC
     umask 077
     cd "$base/personal"
     logs=$(mktemp -d "$base/personal/restart.XXXXXXXX")
     printf 'Private restart files in %s\n' "$logs"
     KORA_PERSONAL_CODEX="$codex" exec "$base/app/bin/kora" api --port 8000 >"$logs/output" 2>"$logs/service.log"
   )
   ```

   Wait for `api.serving_bound` in the new directory's `service.log`. Reconnect the operating client with the original MCP credential. Compare the saved result, attempt ID and usage with the first read.

The synthetic issue is a rehearsal. For [personal acceptance](README.md#personal-use), choose a real task, write down how to check the result in advance and repeat this workflow on a clean Mac with a live agent.

To schedule a checked report, follow the [Friday walkthrough](../examples/friday-report/README.md). The operating client can inspect the schedule. The operator sets and pauses it with the CLI.

### Isolated team storage on Linux

Use a trusted checkout, Bash, OpenSSL and a local Linux Docker engine with Compose, BuildKit and ext4-backed Docker volumes. The Linux VM in Docker Desktop can supply the engine. The build needs network access to fetch pinned images, Python wheels, pnpm and frontend packages. Run from the repository root.

```sh
bash deploy/team/check.sh
```

The [launcher](../deploy/team/check.sh) generates a private project name and disposable credentials. The [Compose file](../deploy/team/compose.yaml) publishes no ports and uses an internal network. PostgreSQL and RustFS keep separate project volumes. The bucket setup enables object versions. The [test image](../deploy/team/Dockerfile) builds a wheel from the sdist offline after installing the locked dependencies. The check runs as an unprivileged user with a read-only container filesystem. Local artifact staging requires its own anonymous ext4 volume. A tmpfs or overlay staging root fails the local provider checks.

Expect three passing [phases](../tests/team_authorization/compose.py).

1. Apply the database migrations, deploy the feedback graph, start a run and check the saved answer. Repeat each conditional copy of the request, summary and session. Remove the application container and staging volume, then remove both services while keeping their data volumes.
2. Restart PostgreSQL alone. A fresh application must return HTTP 503 for the authorized result read while the object service is unavailable.
3. Restart RustFS. A fresh application verifies the result, graph version and usage for the authorized colleague. A caller from another namespace must receive HTTP 404 (`API001`). Missing or revoked transcript access must return HTTP 403. None of these refusals may read objects.

The exit handler removes only this project's containers, network, volumes and locally built image, then checks for remaining project resources. Pulled images and shared build caches stay in place. A forced kill or daemon loss can prevent cleanup. Use the printed project name to identify any leftovers before removing them.

The test uses the existing offline OIDC exchange, scheduler, private worker API and recorded supervisor. It exercises the HTTP application in process. It has no external identity service, model traffic, general S3 lifecycle qualification or [Docker execution runtime](architecture.md#deployment-choices). The image includes test dependencies and uses disposable service credentials. Keep it isolated from real deployments.

The [team deployment](../deploy/team-server/README.md) has separate [offline Compose checks](../tests/team_authorization/test_team_compose.py). The image and Compose require a CA-verified HTTPS `GET /healthz` on port `8443` and, with OIDC and a configured worker port, on the dedicated worker listener (`8444` in Compose). Docker Desktop’s Linux arm64 engine ran PostgreSQL and RustFS natively and built both Linux amd64 images under emulation. Database upgrade, team bootstrap, worker token issuance and server health passed with the bundled security settings. The server passed with and without OIDC configuration. Native Linux x86_64 verification and separate `seccomp`/`prctl` serving-barrier checks remain pending.

The [local worker integration tests](../tests/team_authorization/test_team_local_worker.py) run the CLI in a separate process against the dedicated TLS listener on SQLite and PostgreSQL. Offline executables speak the Claude Code, Codex and Pi protocols using disposable keys. The Claude peer checks a private profile, the selected model, image and skill inputs, and an explicitly enabled MCP server. Reject subscription authentication and a mismatched executable digest. Check branching, retry, subgraph exports, a feedback report, tool events, patch capture, usage and the saved trace. During cancellation the peer ignores the interrupt. Verify process exit and dispatcher closure before checking that no attempts remain outstanding. To check the [Compose deployment](../deploy/team-server/README.md), register the bundled worker on the primary listener without OIDC, then use the dedicated listener with OIDC and run a graph with both a transform and an agent. Verify its output and API-key usage as a separate reader. These checks do not qualify live model access or Docker cgroup isolation.

The [worker token tests](../tests/team_authorization/test_team_bootstrap.py) cover closed stdout, a read-only descriptor and redirection to `/dev/null` during `kora db issue-worker-token`. Refusing issuance must leave the worker eligible for a first token. Refusing `--rotate` must leave the current token valid.

### Local webhook checks

Exercise the [signed delivery](interfaces.md#receive-a-local-webhook) with synthetic keys and a local server. Use both metadata databases for the [migration](../tests/db/test_webhook_binding_migration.py), [HTTP and key checks](../tests/api/test_webhooks.py), [team HTTPS clients](../tests/team_authorization/test_webhooks.py) and [start and replay checks](../tests/engine/test_webhook_start.py). The [personal scenario](../tests/api/test_webhook_scenario.py) uses a recorded response, closes the SQLite service and reads the saved output after reopening it. It also checks that the delivery signature cannot read the output. No external webhook service, provider credential or subscription is required.

### Docker supervisor restart on Linux

Run this [opt-in probe](../tests/plugins/runtime/docker/lifecycle.py) on the Linux host of an empty, disposable Docker Engine with a private Unix socket, Engine API 1.45, pidfds and a visible cgroup v2 hierarchy. Use the default Docker or systemd cgroup layout. Preload the Python 3.11.18 Bookworm image from the [team build](../deploy/team/Dockerfile) into the containerd image store. Its image ID must match the pinned index digest. The probe never pulls an image. Pass the local socket path explicitly.

```sh
python3 -I tests/plugins/runtime/docker/lifecycle.py /run/docker.sock
```

Expect `Docker lifecycle verified`. The test kills its first supervisor once the candidate has a child in another session. A fresh process checks the full container ID, labels, image and unchanged start state. It refuses a different attempt, domain or container and stops the original job. The host verifies both process exits with pidfds, cgroup removal and continuity of a second disposable job. Both candidates ignore SIGTERM and have no external network or control mounts. Only the Engine and host supply evidence. Cleanup checks that each owned container and its anonymous workspace volume are gone.

Use the same empty Engine and the synced development environment for the [file transfer check](../tests/plugins/runtime/docker/transfer_probe.py). Run `uv run --no-sync python -m tests.plugins.runtime.docker.transfer_probe /run/docker.sock`. It verifies request readback, output and log reads after shutdown, offset handling and cleanup. It repeats the run with a changed request and restored permissions. All output reads must then fail integrity verification.

### Docker team execution on Linux

The [opt-in test](../tests/team_authorization/docker_execution.py) starts the team applications, a private HTTPS worker listener and a Docker worker. It exercises native Claude Code, Codex and Pi through a saved result and trace read by another user. It also cancels a running Pi attempt and kills a worker after container startup. A fresh worker recovers the grant history and retires the original container twice to verify replay. The multi-grant attempt remains outstanding.

Use a disposable Linux ARM64 host with the [Engine setup above](#docker-supervisor-restart-on-linux), the synced development environment and a trusted clean checkout. The account needs the private `/run/docker.sock`, access to the host cgroup hierarchy and permission to start a new session. Start with an empty Engine. The tests can also run alongside their own pinned PostgreSQL fixture. Keep user credentials and personal profiles off this host.

Place `codex-aarch64-unknown-linux-musl.tar.gz` from [Codex 0.179.0](https://github.com/openai/codex/releases/tag/rust-v0.179.0) and `pi-linux-arm64.tar.gz` from [Pi 1.10.0](https://github.com/earendil-works/pi/releases/tag/v1.10.0) in `$archives`. Save the uncompressed [Claude Code 2.1.302 Linux ARM64 executable](https://downloads.claude.ai/claude-code-releases/2.1.302/linux-arm64/claude) as `$archives/claude-linux-arm64`. Its [manifest](https://downloads.claude.ai/claude-code-releases/2.1.302/manifest.json) lists SHA-256 `2bd4f4e5ed5cb09955b490098f745321cb5491e7ea8c752ba1e3bb010cdadb10` for `linux-arm64`. The [builder](../tests/plugins/runtime/docker/build_candidate.sh) checks the executable and both archive digests and uses committed sources from `HEAD`. Host dependency setup can fetch hash-pinned wheels. Docker builds with networking disabled. The [test entrypoint](../tests/plugins/runtime/docker/candidate.py) accepts one specific synthetic request on the container's loopback interface.

```sh
set -eu
export DOCKER_HOST=unix:///run/docker.sock
image=$(bash tests/plugins/runtime/docker/build_candidate.sh \
  "$archives/codex-aarch64-unknown-linux-musl.tar.gz" \
  "$archives/pi-linux-arm64.tar.gz" \
  "$archives/claude-linux-arm64")
KORA_TEST_DOCKER_IMAGE="$image" KORA_TEST_DATABASES=sqlite,postgresql \
  setsid --wait "$PWD/.venv/bin/python" -I -m pytest -q tests/team_authorization/docker_execution.py
docker image rm "${image%@*}"
```

Expect ten passing cases across the two databases. Each successful session reports `{"ok":true}` and fixture usage of 100 input and 10 output tokens. Confirm that both the container and its volume disappear. The check supplies an internal server binding, a test identity exchange and a loopback model reply. It does not qualify a live provider, a production image, Git publication or the bundled Compose worker. The [ordinary HTTPS test](../tests/team_authorization/test_team_docker_path.py) uses a private Engine peer and needs no candidate image. Team worker tests ask the operating system to assign a port when the TLS listener opens. Clients connect to that bound port so another process cannot take it between setup and startup.

### Team Git patches

With SQLite and PostgreSQL, run the [migration](../tests/db/test_migration_0047_attempt_patches.py), [storage](../tests/db/test_attempt_patches.py), [worker contract](../tests/team_authorization/test_team_http_worker.py), [local worker](../tests/team_authorization/test_team_local_worker.py), [server restart](../tests/team_authorization/test_team_server_cli_and_worker.py) and [client parity](../tests/team_authorization/test_team_patches.py) tests. Use the local TLS and synthetic agent fixtures. The restart test uses a separate SQLite file.

The [completion tests](../tests/team_authorization/test_patch_wire.py) use a single Git step over TLS with server storage on. Without the patch header, the worker keeps the file locally and the server returns an empty list. With the header, pad a valid completion to the original request budget plus the actual encoded patch length. One more byte must return HTTP 422 and leave the attempt claimed with no stored patch. The exact boundary must succeed on that same attempt. The [branch tests](../tests/team_authorization/test_team_local_worker.py) cover Git attempts that follow other steps.

Compare the patch with the file next to the worker's real Git worktree. Check both storage choices, an empty file, the 8 MiB boundary, an earlier successful step on a failed run, mismatched attempt and commit, and refusal before artifact staging. Compare several pages through HTTPS, SDK and CLI and the same last page through operating MCP. Check no overwrite, file mode, response integrity, revocation during a read, and expiry before and after cleanup. The [browser tests](../web/tests/browser/run-patches-api.test.ts) and [run inspection](../web/tests/browser/run-inspection.ts) cover explicit download, cancellation and session changes. No external provider or repository is required.

In the [history error check](../web/tests/browser/live-run.ts), finish each patch listing before requesting the earlier or latest events. The [cancellation check](../web/tests/browser/run-patches.ts) holds the listing open during each action. Verify that the browser cancels that request, reports the separate connection failure for events and shows no stale patch controls.

### Offline team worker

Run `uv run --no-sync pytest tests/team_authorization/test_team_worker.py` on SQLite and PostgreSQL. To verify packaging, build the wheel from the sdist, install it into an isolated environment with the test dependencies and run the same test module with that environment's `python -I -m pytest`. Check that the imported worker and service files match the wheel.

The [scenario](../tests/team_authorization/test_team_worker.py) compiles the feedback graph and exercises OIDC with a local signing key, the scheduler, authenticated private worker requests, artifact storage and authorized result reads after reopening the database. The recorded supervisor uses an in-memory Codex exchange and supplies process evidence. The test covers revocation, cancellation and refusal of personal billing and weaker closure evidence. It spends no model quota and establishes neither native isolation nor real provider access.

At DEBUG the same scenario exercises the existing `engine.worker.registered`, `engine.attempt_claim.prepared`, `engine.heartbeat.prepared` and `api.run_result.finished` diagnostics. Inspect the registration replay flag, claim outcome, heartbeat event count and result code, row count and byte count. Keep tokens, prompts and answers out of diagnostics.

The [product label test](../tests/team_authorization/test_product_label.py) starts its Unix socket responder when the repair plan begins each check. This keeps adapter setup and worker execution outside the three-second accept timeout. For each incident the verifier must see the original once at admission, then the same original and a proposal during review. Paused or stale deliveries and replay must add no requests.

### Recorded staging decisions

Follow the [offline stand](../examples/support-topic/evals/README.md) to freeze both pins and run the two decision journeys. With both database fixtures available, run `KORA_TEST_DATABASES=sqlite,postgresql uv run --no-sync pytest tests/team_authorization/test_evaluation*.py`. The [corrected journey](../tests/team_authorization/test_evaluation_rollback.py) drives eight fresh runs through local HTTPS. After each scheduler turn completes promotion and admission, the recorded worker must obtain the run on its first claim. A final scheduler turn seals the last result before the report request. Check the first regression and cancellation, then promotion, duplicate replay, retained pins, guarded rollback and rejection of the stale selection revision. The remaining tests exercise the grants, changed worker replies, missing originals, conflicting decisions, timeouts and real CLI, operating MCP and Python clients.

The [browser checks](../web/tests/browser/evaluations.ts) verify keyboard review, light and dark layouts at 1280, 768, 375 and 320 pixels, stale rejection, stopping during progress, rollback after expiry and removal of protected detail on access loss. Run `pnpm --dir web run test:browser` with the pinned Chromium shell.

### Team release in Chromium

Run this offline check on Linux with a private workspace, ext4 for `/tmp`, Git, `/usr/bin/certutil` from `libnss3-tools` and the browser dependencies from the [CI workflow](../.github/workflows/ci.yml). Run from a trusted checkout with the pinned tools. For both databases use Docker and set `KORA_TEST_DATABASES=sqlite,postgresql` on the pytest command.

```sh
(
  set -eu
  base=$(mktemp -d)
  trap 'rm -rf -- "$base"' EXIT
  export UV_LINK_MODE=copy
  app="$base/app"
  UV_PROJECT_ENVIRONMENT="$app" uv sync --locked --all-extras --group build --no-install-project
  pnpm --dir web install --frozen-lockfile
  pnpm --dir web exec playwright install --only-shell chromium
  uv build --out-dir "$base/dist"
  uv pip install --python "$app/bin/python" --no-deps "$base"/dist/kora-*.whl
  PATH="$app/bin:$PATH" KORA_TEST_DATABASES=sqlite \
    "$app/bin/python" -I -m pytest tests/team_authorization/installed_browser.py
)
```

The [fixture](../tests/team_authorization/installed_browser.py) serves the wheel’s console over loopback HTTPS. An editor publishes versions A and B from Git with the CLI. A colleague opens B in [Chromium](../web/tests/browser/team-release.ts) and enters four messages. The editor runs `kora set-default` to restore A, expecting B as the current version. The colleague submits the open form. The map must load B’s version ID and show the `triage` step. Expect one turn with B’s prompt and the four messages. After a service restart and a fresh sign-in, the catalog should offer A and the saved result for B should match the original response byte for byte. Check the same version and step on the reopened map. Open **Run identifiers** to confirm the graph version and final attempt. The colleague should see the same four classifications in the structured artifact’s complete inline preview. The session artifact should have no preview. The editor lacks transcript access and should receive a 403 with empty error details for the result. Artifact metadata and digests remain visible to the editor, with the preview redacted.

The test supplies signed OIDC replies and uses the [recorded supervisor](../tests/team_authorization/test_team_worker.py). It spends no model quota and makes no claim about live provider access or native isolation. The browser sends only a login nonce, run ID, result and artifact digests and fixed stage names through a private pipe. The check writes no screenshots or traces.

### Team Inbox in Chromium

For this opt-in [Inbox check](../tests/team_authorization/installed_inbox.py), use the [Linux setup and wheel build above](#team-release-in-chromium) with Docker. Replace the final pytest command inside the subshell with

```sh
PATH="$app/bin:$PATH" KORA_TEST_DATABASES=sqlite,postgresql \
  "$app/bin/python" -I -m pytest tests/team_authorization/installed_inbox.py
```

An editor publishes the [review graph](../examples/review/graph.py) from Git and starts it in [Chromium](../web/tests/browser/team-inbox.ts). A teammate uses a separate disposable session to check the saved classifications, versions, digests and token counts, then approves with feedback. After the service and worker restart, a fresh session should see an empty Inbox. Expect HTTP 409 for a conflicting answer, the same result, one recorded decision and no new work.

The browser uses loopback HTTPS and receives real Kora responses. The fixture supplies locally signed OIDC replies, a fixed clock and a recorded supervisor with synthetic output, usage and process evidence. Expect partial usage coverage and no dollar estimate. No external account, live model or paid quota is involved.

For the opt-in [commit review check](../tests/team_authorization/installed_bound_inbox.py), use the same Linux setup and wheel build with [Git 2.43 or newer](../src/kora/plugins/vcs/git/tools.py). Run this final command inside the subshell.

```sh
PATH="$app/bin:$PATH" KORA_TEST_DATABASES=sqlite,postgresql \
  "$app/bin/python" -I -m pytest tests/team_authorization/installed_bound_inbox.py
```

This check uses the installed console with the stock [team server composition](../src/kora/standalone/team_server.py), [local Git configuration](architecture.md#opting-in-to-commit-reviews) and signed synthetic OIDC replies. A [fixture](../tests/team_authorization/commit_review.py) creates a temporary bare repository and opens a trusted bound wait with synthetic upstream evidence. In [Chromium](../web/tests/browser/team-bound-inbox.ts), approving an unchanged head should record the reviewer, revision and feedback. If the candidate moves before approval, expect HTTP 409, an invalidated request showing both the original commit and the new head, and no recorded decision or approver.

For local HTTPS, CLI, MCP and decision checks without Chromium, run

```sh
KORA_TEST_DATABASES=sqlite,postgresql uv run --no-sync pytest \
  tests/team_authorization/test_team_commit_review.py tests/team_authorization/test_bound_inbox_session.py \
  tests/api/test_bound_inbox.py tests/api/test_console_bound_inbox.py tests/engine/test_bound_approval.py
```

Check that v1 works with the opt-in absent, worker routes never advertise reviews and invalid configuration refuses startup. Compare the exact commit, check digests and revision across clients. Verify that rejecting a commit with no gates succeeds, a replay after restart cannot record a second decision and a stale revision cannot invalidate another review. Delete or move the branch and check durable invalidation. Remove the repository and restore it to check retry without a recorded decision. Revoke the reviewer or graph account while Git is in flight and check rollback and resource release. These checks use no external Git host, agent, publishing credentials or dispatch.

### Installed team agents with local responses

Use a trusted checkout, the pinned tools above, Docker for PostgreSQL and the [Apple silicon executable](#codex-with-a-chatgpt-subscription). This check needs no sign-in. Run from the repository root in a fresh private prefix. The existing manifest writer only inventories the installed release. Only the tests read `KORA_TEST_TEAM_CODEX` and `KORA_TEST_TEAM_PI`. The service has no environment switch for this profile.

```sh
(
  set -eu
  umask 077
  base=$(mktemp -d /private/tmp/kora-team.XXXXXXXX)
  app="$base/app"
  mkdir -m 700 "$app"
  UV_PROJECT_ENVIRONMENT="$app" uv sync --locked --all-extras --group build \
    --no-install-project --link-mode copy
  pnpm --dir web install --frozen-lockfile
  uv build --out-dir "$base/dist"
  mkdir "$app/kora-release"
  set -- "$base"/dist/kora-*.whl
  uv pip install --python "$app/bin/python" --no-deps --link-mode copy "$1"
  cp "$1" "$app/kora-release/kora.whl"
  chmod 600 "$app/kora-release/kora.whl"
  "$app/bin/python" -I -B scripts/install_personal.py
  umask 022
  PATH="$app/bin:$PATH" KORA_TEST_DATABASES=sqlite,postgresql \
    "$app/bin/python" -I -m pytest tests/team_authorization/installed_claude.py
  PATH="$app/bin:$PATH" KORA_TEST_DATABASES=sqlite,postgresql \
    KORA_TEST_TEAM_CODEX=/absolute/path/to/codex-aarch64-apple-darwin \
    "$app/bin/python" -I -m pytest tests/team_authorization/installed_codex.py
  PATH="$app/bin:$PATH" KORA_TEST_DATABASES=sqlite,postgresql \
    KORA_TEST_TEAM_PI="$HOME/.local/share/kora/pi/1.10.0/pi" \
    "$app/bin/python" -I -m pytest tests/team_authorization/installed_pi.py
)
```

The [Claude Code scenario](../tests/team_authorization/installed_claude.py) checks the installed wheel with an offline CLI peer and a disposable key. It verifies the selected release, usage and restart, rejects subscription credentials and a mismatched binary, and checks recovery after invalid output and cancellation. It requires no native Claude binary.

The [Codex scenario](../tests/team_authorization/installed_codex.py) and [Pi scenario](../tests/team_authorization/installed_pi.py) run the pinned app-server or CLI with a one-use credential against a local Responses peer. The signed OIDC replies are synthetic. The console routes run in process. An editor publishes a Git revision. A colleague selects it and starts it after another publication. Expect one execution on replay, API-key usage, an identical result after reopening the database and a fresh login, and refusal without a worker. The editor lacks transcript access.

The Codex module also runs [CI decision](../examples/ci-decision/graph.py) through `kora run` with a recorded personal worker. An Editor publishes identical IR from a pinned Git commit. A separate Admin enables the graph through the in-process admin API on the same team database. A Viewer with Operator and transcript access starts that version in the console with a different synthetic log and retries with the same key. Expect one team attempt. The peer checks the qualification and decision schemas. The test checks both decisions and quotes against the logs.
A second Viewer reads the same saved inputs and result as the Operator. The Admin revokes only `transcripts` for that Viewer. Expect 403 on `/inputs` and `/result` for the completed run. After the Admin restores access, the same Viewer token must retrieve the identical saved inputs and result. This offline exercise runs outside `serve-team` and Docker.

Check refusal on a wrong challenge, missing credential acknowledgement and registry replacement. Check cancellation and graph account revocation before dispatch and during a turn. Inspect process exit, dispatcher evidence and retained capacity. A separate sandbox check denies access to a sibling file. These checks establish no live provider or hostile-workload qualification. Keep real starts [closed](trust.md#installed-team-execution).

### Ordinary subgraph execution

Run the [exit](../tests/engine/test_subgraphs.py), [retry](../tests/engine/test_subgraph_retries.py), [scheduler](../tests/engine/test_subgraph_scheduler.py), [deadline](../tests/engine/test_subgraph_deadlines.py), [cancellation](../tests/engine/test_subgraph_cancellation.py) and [recovery](../tests/engine/test_subgraph_recovery.py) scenarios against SQLite and local PostgreSQL. They use local worker evidence and structured outputs without provider calls.

```sh
KORA_TEST_DATABASES=sqlite,postgresql uv run pytest tests/engine/test_subgraph*.py tests/db/test_branch_iterations.py tests/engine/test_graph_retry_policies.py tests/engine/test_claim_timing.py
```

Check the selected local path, immutable input versions and invariant lineage after reopening the database. Exercise competing schedulers, retry exhaustion, stale output bytes, the exact deadline, cancellation before and after dispatch, lease recovery and grant replay. Uncertain attempts still count against capacity. Verified closure releases that charge.

## Source checks and distributions

On packaging PRs the [package workflow](../.github/workflows/packages.yml) exercises a tag version different from the development version. It checks relocation on four native runners, Homebrew on macOS and APT on Debian and Ubuntu. A [publication rehearsal](../scripts/release/test-publish.sh) uses local Git repositories, a disposable signing subkey and simulated GitHub responses. It exercises an interrupted upload and a resumed publication. Manual runs of the package workflow also run those checks. Neither event can publish.

In the [release cycle](releases.md#release-cycle), publishing a GitHub pre-release starts only the native builds and packaging. Each build verifies the [relocated bundle](../scripts/release/check_bundle.py) offline on its GitHub runner. Release builds skip the installation matrix, publication rehearsal and live agents. The publisher runs trusted code from `master` and accepts only a successful release build from this repository initiated by an owner. It checks the commit and live tag, release ID, artifact ID, digest and build attempt before consuming the approved packages. It never executes code from the downloaded archive.

[Contributor rules](../AGENTS.md) govern changes. Review proposed instructions against the trusted base. Keep source checks, pin verification, package boundaries, native artifact provenance and the test against suppressed checks. Compare a built wheel, sdist, installed entry points and packaged web assets when the changed behavior depends on them. A source test cannot prove which binary the installed application started.

Retain the exact approved exceptions for the launch gate and adverse-outcome fixtures. Keep functional checks on Linux and macOS, integration parity on SQLite and PostgreSQL, and real provider conformance. A fake that passes the provider contract can test scheduling. It cannot establish native isolation or behavior on a real code host. Ordinary tests use local inputs, isolated services and explicit synchronization. Preserve cleanup after success, failure, cancellation and shutdown.

Database tests run on both backends by default. Use `KORA_TEST_DATABASES=sqlite` or `KORA_TEST_DATABASES=postgresql` for a focused run. When the inputs differ by backend, pair each input with its database using [database_cases](../tests/support/database_cases.py). Run a shared control once per selected backend and keep each distinct migration or transaction state.

A narrow configuration exception must name the affected check and location, preserve the checks elsewhere, and explain the reason in the PR. Keep the matching [configuration regression](../tests/architecture/test_no_suppression.py) current. If the exception cannot be isolated, fix the source. Never suppress a check inline or turn it off globally.

Use real components and conformance-tested fakes for internal behavior. At an external service boundary a test may inject a mock of the remote client. Use `create_autospec` with an explicitly imported external client class. The checker recognizes HTTPX clients and the Claude SDK client. Do not patch internals, modules or environment variables. Do not contact real providers in deterministic tests. Test metadata behavior on SQLite and PostgreSQL.

### Scanner coverage

[CodeQL](../.github/workflows/codeql.yml) runs in CI for Python, JavaScript, TypeScript and Actions. [OSV-Scanner](../.github/workflows/osv-scanner.yml) checks introduced dependencies on PRs, including recursively discovered harness, CI and documentation locks. Discovery lets the scanner compare against a base that predates a lockfile. Full scans cover the six locks below. The [CEL exceptions](../.github/osv/common-expression-language/osv-scanner.toml) apply to the binding's Rust lock alone. [Gitleaks](../.github/workflows/gitleaks.yml) checks incoming history on PRs and master pushes, and all history weekly or on dispatch.

The [scanner wrapper](../scripts/ci/secret_scan.py) reserves exit code 41 for a rule match. Inspect matches privately. Other nonzero codes indicate an incomplete scan. Both outcomes fail the check. The wrapper also rejects error output even when the scanner returns zero. Keep finding contents out of logs and reports.

Only weekly and manual full scans exempt ten reviewed Git citations. The `sourcegraph-access-token` rule matched five commit IDs on lines 3, 319, 327, 337 and 501 of `knowledge/reviews/architecture-critique-2026-10-16.md` in the original revision `b07400b4` and merge `6e772e3c`. The wrapper verifies both historical files by SHA-256 before writing temporary fingerprints scoped to the full revision, path, rule and line. Missing or changed content and a repository `.gitleaksignore` fail the scan. Incoming ranges use no exceptions. A new revision containing the same match still fails.

The three `serde_json` exceptions tracked in [#2238](https://github.com/realkarych/kora/issues/2238) expire on 2027-01-19. Recheck them when a new CEL binding ships and remove them once the verified binding and its matching Rust lock resolve the findings.

To run the full dependency and history checks locally with the scanners installed, use these commands.

```sh
osv-scanner --lockfile=uv.lock --lockfile=web/pnpm-lock.yaml \
  --lockfile=docs/pnpm-lock.yaml \
  --lockfile=.github/osv/common-expression-language/Cargo.lock \
  --lockfile=src/kora/plugins/harness/pi/bridge/pnpm-lock.yaml \
  --lockfile=.github/mermaid/package-lock.json
uv run --no-sync python - <<'PY'
from pathlib import Path
from scripts.ci.secret_scan import command, scan, scan_range

root = Path.cwd()
scope = scan_range(root, "workflow_dispatch", {})
raise SystemExit(scan(Path(command("gitleaks")), root, scope))
PY
```

### Documentation inputs

When a build, test, generator or fixture starts reading Markdown, check its inputs in both revisions, even for unchanged documents. In that PR, either keep the reader running on editorial changes or require full CI for its inputs and add a regression test.

Tests read import invariants from the architecture chapter, CEL limits from the graph chapter and shell-policy vocabulary from the trust chapter. Changes to those three chapters require full CI. Preserve schema pointer coverage in [the IR tests](../tests/ir/test_ir_schema_generation.py).

The [tutorial tests](../tests/api/test_docs_tutorials.py) check the [overview](../docs/src/content/docs/index.md), its translated bookmarks and tutorial links. They run commands from the [CI tutorial](../docs/src/content/docs/ci-tutorial.md), [Run and read the result](../docs/src/content/docs/ci-run.md), [Tag support messages](../docs/src/content/docs/first-graph.md), [Build a multi-step graph](../docs/src/content/docs/graphs.md), [Runs and diagnostics](../docs/src/content/docs/runs.md) and [Troubleshooting](../docs/src/content/docs/troubleshoot.md). Changes under `docs/` run full CI in either language.

For pull requests, `change-scope` checks out the full history and runs the [classifier](../scripts/ci/editorial_scope.py) from the base revision. An unknown input, incomplete comparison, mixed change or structural edit requires full verification. On pushes to master, scheduled runs and manual runs, the same step selects full verification without checking out the repository.

Keep the JSON, YAML and CSV source files at their existing paths under [knowledge](../knowledge/). These are machine inputs and reference observations, including schema examples and conformance corpora. Keep engineering contracts in [design](README.md) and user instructions in the [user guide](#user-documentation).

## Pull request checks

[CI](../.github/workflows/ci.yml) checks types, formatting, lint, source policy and package boundaries on pull requests. The trusted classifier inspects the entire Git change. The fast path covers eligible Markdown, top-level console views, the console opener and the [listed command tests](../scripts/ci/editorial_scope.py). The console path exercises the installed UI, opener and browser. The command test path runs all five listed CLI, API and MCP test modules plus parity on both metadata databases with both Linux Python versions. Build the second installation from the same Git revision in a fresh directory to isolate the native extension and virtual environment. The import checks guard against other tests depending on those five modules. Browser tooling and trigger parsing have additional consumers and require full CI. A change to shared code, the database, dependencies, CI or an unknown path runs the full suite. When adding a consumer outside a focused group, widen the group or return its paths to full CI. Never infer success from a missing check.

The three required Scaffold status names keep the Python patch numbers registered in branch protection. The [test matrix](../tests/scaffold_evidence.py) identifies the interpreters that actually run. The [lane planner](../scripts/ci/lane_plan.py) estimates test durations for each environment using [module timings](../scripts/ci/lane_durations.json) from verified CI results. The refresh command requires one complete, successful master run. For a new module, each test gets the 90th percentile of recorded per-test rates. Weight each module by its test count up to the mean module size rounded down so that large parameter sets cannot dominate the estimate. Keep recorded modules together whenever they fit in a child. Distribute tests from unrecorded modules individually to limit the effect of a bad estimate. Start with the least loaded child that has no unrecorded test and can fit the new test. When none qualifies, use the least loaded child overall.

The planner sorts the estimated test groups once per environment and tries increasing lane counts until the first fit. Each job reconstructs its assignment from its own collection. The evidence check compares each collection with the first one in that environment, including every test ID regardless of order. Timing reports reuse one assignment per matching environment and verification independently reconstructs it.

The [lane limits](../scripts/ci/lane_limits.py) allow up to 88 general lanes on `ubuntu-24.04` for each of Python `3.11.18` and `3.15.3`. The limit on `macos-15` with Python `3.11.18` is 64. Each general job runs three children with a planning target of 210 seconds per child. A test longer than the target must occupy its own child. The planner skips counts that cannot fit even if every such test used exactly one target.

The limits leave room for 75% more tests in the current module mix with 10% slower execution. Copying three out of every four tests in sorted order and raising all estimates by 10% projected 80 and 78 Ubuntu lanes and 54 macOS lanes. New modules can consume capacity faster until their first measurement.

The three Scaffold test matrices, Scaffold evidence and Console browser checks each have a 20-minute job deadline. This includes setup and cleanup. Scaffold test lanes still warn after 450 seconds so a slowdown is visible before a timeout. Keep the acquisition budgets and individual test deadlines unchanged.

After verified daily or manual Scaffold runs on master, the evidence job publishes a candidate `lane_durations.json` in `scaffold-durations-attempt-<attempt>` for 14 days. Compare both profiles on the same collection in the candidate preparation log. The four independent projections add 181 or 500 tests in a new module, increase all weights by 10%, or add one 420-second test. These projections cannot extend the matrix. An actual collection that exceeds the approved limits fails planning without emitting a partial matrix. Check the run, attempt, revision and successful completion of the entire CI workflow before proposing the table in a reviewed PR. CI reads only the checked-in table.

The one-time Ubuntu refresh used attempt 1 of successful PR run `52329855664`. Its checkout `5193bbf5`, requested revision `7121ec06` and master commit `672fc367` share tree `95864b24`. The PR ran only specialized macOS jobs, so this refresh kept the macOS general profile from master run `51969500819`. The next complete master refresh replaces all three profiles together.

List the specialized jobs for both Linux interpreters before the general jobs. The macOS matrices run in sequence with up to four concurrent jobs per matrix. Start with the type and static checks, followed by launcher jobs 1–3. Put the two local runtime jobs before launcher jobs 4–7 so the shorter jobs can free slots for installed storage checks. List source storage last. When assessing the order or the concurrency limit, compare runner acquisition failures, queue time and completion time across concurrent workflows.

The `worker-graphs` job runs two integration tests in one pytest process, without other test processes on the runner. The [Team TLS branch test](../tests/team_authorization/test_team_local_worker.py) exercises Codex, Pi and Claude on SQLite and PostgreSQL on both Linux interpreters. The scheduled and manual macOS matrix runs the three SQLite cases. Each job also runs the [personal worker coverage test](../tests/api/test_personal_dag_coverage.py) once on SQLite. The Team worker has 45 seconds to reach closure. The personal scenario keeps its 180-second completion deadline and the worker's normal heartbeat limits.

Leave the other worker tests in the general jobs. Require exactly seven results per Linux interpreter and four on macOS. Include them in the comparison with the complete collection and exclude their times from general job estimates.

On macOS, `type-checks` runs strict Pyright over the full project with the pinned Node version. It skips the frontend installation. `static-checks` builds the distributions offline, checks the lockfile and runs Ruff, frontend lint and the frontend build. Each job reports success only after the final sync and dependency comparison. The evidence job requires both reports from the same workflow run, attempt, checkout and requested revision. Neither job publishes test results.

The Linux static jobs check the lockfile and run Ruff before the frontend installation and package builds. Keep the final sync and the comparison of dependency files. The static frontend build includes type checking. The browser job type checks and lints first. Its [runner](../web/tests/browser/run.ts) builds the production assets once and verifies their hashes after the checks. The installed console still exercises a separate distribution.

With Python 3.11, the Linux static checks job runs the source storage tests. On macOS, a dedicated `storage-source` job runs those tests and publishes their evidence. On both platforms, the two installed conformance jobs share a [partition](../tests/scaffold_evidence.py) of the collected tests. Both installed macOS jobs verify the frontend artifact from the same workflow attempt. The evidence check compares each selection and its results with the complete collection and rejects gaps, duplicates and tests run by the wrong job.

The [local runtime partition](../tests/scaffold_evidence.py) assigns each launcher test to one of seven macOS jobs or two Linux jobs. When rebalancing, compare the full test IDs and JUnit timings across jobs and allow time for setup and cleanup.

On Linux, `local-runtime` prepares the full host fixtures, including the NFS mount used by the state root and socket directory checks. The [scoped Ubuntu install](../scripts/ci/ubuntu_nfs_apt.py) skips package description translations for NFS only. It keeps the same package indexes, signed repository metadata and acquisition deadlines. The `local-runtime-2` tests only need the 16 MiB tmpfs for disk exhaustion. This job mounts it without installing an NFS server. Both jobs still check unit collisions and tear down their fixtures.

The macOS [workspace spelling tests](../tests/plugins/runtime/local/test_workspace_target.py) own a disposable APFS image. If normal detach reports a busy device, cleanup checks the image file, attachment and whole device again before one more normal detach within the original 30 seconds. A changed identity, a second refusal or an expired deadline fails the test. Cleanup never forces an eject. It verifies that the image and mounts are gone before deleting the file.

On macOS, keep the three installed Pi modules in separate launcher jobs.

| Job | Tests |
| --- | --- |
| 1 | Native Pi launch cases without another assignment, including supervisor failures `http-401`, `http-429`, `http-500`, `error`, `timeout` and `invalid` |
| 2 | Installed Pi harness suite |
| 3 | Launcher, bound native launch and installed Pi read |
| 4 | Native Pi tools except `test_pi_mcp_*` |
| 5 | Installed Pi sequence and the remaining supervisor cases |
| 6 | Installed Pi doctor, pin, key read and closure retry checks |
| 7 | Claude launcher, native Pi MCP tools, changed installation entries, staged admission and SDK rechecks before activation and key delivery |

On Linux, job 1 runs all of these supervisor, SDK and doctor checks with the native Pi tools. Job 2 runs the launcher, bound native launch and Claude launcher tests alongside the installed Pi read, sequence and harness suite modules. These three Pi modules share one core wheel build in one pytest session. Each of the three installs its own copy in a separate environment. Temporary test wheelhouses calculate the compatible tags once and store dependencies without compression after checking the lock, file sizes and hashes. Allow additional scratch space for these copies. Release builds keep their own packaging settings.

Aim for feedback in 3–5 minutes. Keep the job and cleanup deadlines. Every push to master runs integration tests. Daily and manual CI include the full supported OS and Python matrix. Review the [mutation audit](../.github/workflows/mutation.yml) when investigating relevant gaps. Run benchmarks and load studies as needed. Keep diagnostic studies independent of package publication.

### Investigating CI failures

Start with the failed prerequisites in the Scaffold summary. Before parsing the first JUnit report, the timing step lists missing, empty or unavailable reports and receipts for every expected lane. A failed lane can upload its JUnit results without a success receipt. The evidence check still rejects that lane. For eligible failed runs, the [recovery workflow](../scripts/ci/ci_recovery.py) lists the first unsuccessful step in each affected job and links to the first 20 jobs by reported completion time. A deadline needs explicit evidence. The [rerun rules](contributing.md#ci-reruns) still apply.

When cleanup runs, each incomplete general job reports each affected child's exit status, whether its JUnit file is present and up to six observed phases in milliseconds since process start. If the current test's start would fall outside the last six phases, the report keeps that start and the five most recent phases. Match a test using the first 16 hexadecimal digits of the SHA-256 of its UTF-8 pytest node ID. The zero identifier denotes startup.

The parent waits for children in launch order. If an earlier child stalls, later children can finish and write JUnit files before the parent records their exit statuses. A hard stop can prevent the progress report. Only the required exit records, JUnit reports and verified collection can establish success.

For browser failures, check the last started phase and any reported test module and line. The installed console reports its own stage and failure category. Keep exception text, paths, page data and request contents out of diagnostics.

## Component checklist

Use the applicable rows with the actual diff. A workload in this table identifies a risk to cover when affected. Its presence here does not convert diagnostic timing into a pass threshold.

| Component family | Check focus | Performance and resource-lifetime workload |
| --- | --- | --- |
| DSL/compiler/presets | Determinism, precedence, source locations, client-side Python execution and IR/schema agreement | Compile increasing graph/preset sizes repeatedly. Measure CPU, peak/retained memory, temporary structures and bounded caches. |
| IR/CEL/Jinja/graph validation | Types, cycles, references, bounded evaluation, fan-out/subgraphs and hostile input | Validate/evaluate increasing node/edge/expression sizes, including the NFR-3 workload. Track native/Python allocations, compiled-expression/template caches and failure cleanup. |
| Metadata/state/lineage/retention/cost | Both databases, immutable history, result authority, usage completeness/deltas, retention and arithmetic | Exercise read/write/retention and retry cycles on both databases. Count queries, pool checkouts, sessions/cursors and retained objects. Separate required durable history from disposable state. |
| Scheduler/admission/triggers/waits/retries | Idempotency, locks, capacity/target holds, stale observations, deadlines, recovery and provider-stall fairness | Measure admission/scheduling latency and incremental work. Repeat waits, cancellation, stale-result and recovery cycles. Count tasks, timers, dispatcher slots and correctly retained/released reservations. |
| API/shared Python client/CLI/MCP/generated TypeScript | Operation/schema parity, structured errors, auth, idempotency, pagination, streaming and noninteractive use | Split the surfaces: API pagination/stream/disconnect load, Python client close/cancellation, CLI/MCP repeated invocation and shutdown, generated-client stream aborts. Track buffers, sockets, descriptors and tasks. |
| Product harness skills/shared references | Generation drift, every operation/example and error/recovery hint. Installation in user sessions | Check generated reference/context size and repeated load/lookup work. Runtime measurements apply to an implemented generator or consumer, not to Markdown itself. |
| Worker/supervisor | Epoch fencing, original-domain adoption, checkpoints, journal authority, descendant shutdown and disconnected operation | Split worker and supervisor lifecycles: submit/recover/cancel/finalize and shutdown. Measure relay memory, tasks, pipes, descendants, journals and unresolved handles without premature release. |
| Runtime protocol/local/Docker | Shared conformance, lifecycle, deadlines, idempotency/recovery and actual protected-runtime evidence | Repeat local/Docker create/start/stop/release and recovery paths. Confirm actual descendant/container termination, workspace/volume cleanup, descriptor counts and startup latency separately. |
| Harness adapter protocol, fake, Claude Code, Codex and Pi | Recorded SDK streams, normalization, usage/liveness, version compatibility, hermetic configuration and policy interception | Replay bounded SDK event workloads incrementally. Reconnect/cancel/close and count retained messages, tasks, callbacks and harness/MCP processes. Recorded streams do not prove live compatibility. |
| VCS protocol/Git/other providers | Unchanged canonical graph, inspected revision/destination, history, response-loss reconciliation and no unintended overwrite | Use real local Git operations and disposable remotes. Repeat checkout/seal/publish failure/reconciliation and track processes, pack/temporary storage and response buffers. |
| Approval-channel protocol | Bound content, invalidation, permissions, expiry, durable delivery and uncertain cleanup | Repeat delivery, expiry, invalidation and uncertain cleanup. Measure response bounds, tasks, client connections and retained form payloads versus required compact delivery metadata. |
| Secrets protocol | Namespace rights, minimal environments, redaction, phase-limited credentials and no stored resolved values | Resolve/rotate/release credentials through configured providers. Measure registrations, bounded caches, file handles and redaction matching cost without exposing secret values in evidence. |
| Artifact-storage protocol | Digests, integrity/size bounds, upload/download, retention/failures and local/S3-compatible behavior | Exercise bounded upload/download/cancel/failure and retention. Measure streaming throughput/memory, open files/connections and partial-upload/temporary-storage cleanup. |
| Artifact-type protocol | Schema closure, saved semantics, validation/summaries, compatibility and malicious payloads | Validate and summarize increasing payloads. Measure CPU/peak memory, schema caches and failed-validation cleanup while preserving saved semantics. |
| Observability-exporter protocol | Correlation, bounded buffering, outage independence, drop metrics and redaction | Measure event/redaction cost, queue bytes and sustained slow/broken sinks. Verify bounded loss and shutdown. Include process/pipe/merger memory and continued core progress. |
| Authentication protocol | Namespace/object access, user/service separation, approve/platform/transcripts, cookies/CSRF and tokens | Repeat login/validate/logout/expiry/denial. Measure validation/query work and bounded token/session/cache retention with real API/provider integration. |
| Sensor protocol | Duplicate events, bounded polling, expiry/cancellation, stale ownership and outage isolation | Repeat polling, timeout, duplicate delivery, cancellation and stale-owner results. Measure polling cost, pending tasks/connections and payload cleanup. |
| Policy protocol | Deny precedence, argv indirection, declared tool coverage, protected paths and capability refusal | Evaluate growing rule/argument sets and repeated allow/deny decisions. Measure hook latency, caches/registrations and cancellation cleanup, with real supported interception where required. |
| Provider registry/configuration/distribution | Installed local third-party fixture, `kora.provider` discovery/metadata/configuration, plugin listing and external conformance without core imports | Load/configure/close an installed third-party fixture repeatedly. Measure discovery cost, module/provider caches and owned clients/threads/tasks. Unload only where the protocol promises it. |
| Console | Changed journeys, two operator scenarios, four mutations, unknown/partial/stale states, reconnect/login, keyboard/accessibility, responsive design and tokens | Repeat navigation, graph/log updates, reconnect and unmount under fixed data sizes. Measure interaction/layout cost, heap retainers, DOM nodes, listeners, subscriptions, timers and bounded query caches. |
| Packaging/deployment/migrations | Wheel/web assets, install/start/doctor, deployment/standalone, active-run upgrades, health/readiness and backup/restore | Repeat install/build/start/stop/upgrade/backup/restore as applicable. Measure time/space and temporary files, connections and surviving processes against the lifecycle contract. |
| Development configuration and CI | Test selection, policy consistency, permissions, pinned tools, secret-free evidence and preserved checks | Check selected coverage and workflow duration. Inspect helper/process cleanup if executable tooling changes. Review instructions against the approved base. |

## Performance requirements

NFR-3 retains three separate obligations. Measure scheduling from dependencies satisfied to runtime submission at tens of concurrent nodes. The MVP target is under five seconds. Attribute runtime startup, checkout and command input preparation separately. Relay session events incrementally so operators see activity and budgets can act mid-session. Validate graphs of 1,000 materialized nodes and advance readiness incrementally. This workload is independent of the product exercise with 1,000 separate runs.

## Measurements and qualification

Keep numerical checks in their approved categories. A bounded queue, byte cap, physical release, cancellation deadline or other blocking condition stays blocking. Report process-wide deltas and diagnostic elapsed time separately, including failures to meet a target. Do not average away a violation.

- The pricing 256-second and metadata 120-second comparisons are diagnostic. Keep all 63 pricing cases, 18 parent resource identities, child and cleanup limits, byte limits and job deadlines. Preserve the 60-second cooperative cleanup default outside the shorter adverse test.
- Preserve [CEL logical budgets](graph.md#data-bounds-cost-and-evaluation) and the compact protocol. Historical calibration work does not introduce a new test run.
- Keep the 240-cycle instrumented study in [conformance lifetime qualification](../.github/workflows/conformance-lifetime.yml) and the storage checks in [storage qualification](../.github/workflows/storage.yml). Ordinary lifecycle, cancellation, storage integrity and resource closure regressions remain required.

Owners decide when to release. Full CI, storage measurements, lifetime studies and opt-in live compatibility runs are independent of distribution. Record the exact revision and component versions for each study. Missing, skipped, incomplete, cancelled or failed checks cannot count as successful evidence. Live provider checks remain outside deterministic CI and require separate consent to use a subscription.

### Independent runs

Run the [two-slot scenario](../tests/api/test_worker_slots.py) and the [scheduler limits](../tests/scheduler/test_bounded_slots.py) first. The first two local agent processes must receive their distinct requests before either can answer. Check that a bad answer leaves its peer intact and a subsequent run can use the released capacity. Stop the service with two live turns and a third target waiting. Both processes must acknowledge interruption, close their grants with evidence and release their leases. The third target must receive no grant. A separate case sends a valid request through the wrong slot. The service refuses it, retains the open grant and lets the other slot finish. On SQLite and PostgreSQL, check graph and runtime limits, a smaller registered worker, replay, pending cancellation and recovery of one expired lease while its peer remains current.

```sh
uv run --offline --no-sync pytest -q tests/api/test_worker_slots.py tests/scheduler/test_bounded_slots.py
uv run --offline --no-sync pytest -q -s -x -m measurement tests/measurements/test_independent_runs.py
```

The [measurement](../tests/measurements/test_independent_runs.py) runs 10, 100 and 1,000 distinct targets on one SQLite graph version, first with one slot and then with four. Append `-k '4-'` for the four-slot series alone. Keep the host awake throughout the measurement, which can take hours. On macOS prefix the command with `caffeinate -i` to prevent idle sleep. Worker leases continue to expire while the host sleeps.

At 1,000 entries an exact replay must return its original run and a new target must receive HTTP 409. The first group of local processes waits for every slot at the start of the turn. Each process records its PID before responding. Check the admission and grant intervals independently against the bound. Verify every served result against the input, version, run and attempt, one deliberate failure with no result, closed waits, scheduler drain and resource release. Worker and turn seconds sum overlapping durations. Use elapsed seconds for the batch comparison. This exercise uses local replies and measures independent runs, separate from NFR-3.

### Browser benchmark exclusion

The experimental browser loading and memory comparison and its calibration are retired. Preserve production and development smoke, readiness deadlines, the six failure cases, cancellation including forced and report-collision cases, exact process, descriptor, proxy and temporary storage cleanup, network restrictions and safe bounded artifacts. The affected [console journeys](console.md#inbox) require real browser evidence. Complete both [operator scenarios](console.md#operator-scenarios) before claiming console readiness.
