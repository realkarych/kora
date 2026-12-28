---
title: "Install and check Kora"
description: "Get the CLI with Homebrew, APT or an archive. Check the installation offline and start the CI tutorial without a repository checkout."
sidebar: { label: "Install and check" }
hero:
  tagline: "Check the CLI offline on macOS or Linux. You can also try the recorded examples in your browser before installing."
---

## Install a published package

[Check an existing installation](#check-the-cli) or choose [APT](#apt-on-debian-or-ubuntu) or a [standalone archive](#standalone-archives). Packages include Python and the web console.

### Homebrew on macOS or Linux

```sh frame="none"
brew install realkarych/tap/kora
```

Homebrew verifies and unpacks a private copy in `$HOME/.kora-homebrew` on first use. Keep your home directory private. `kora --version` alone does not unpack the runtime.

## Check the CLI

<div class="modes" data-choices="How to follow along">
<div data-option="On your own">

Open a new terminal and run both commands.

```sh frame="none"
kora --version
kora demo
```

</div>
<div data-option="With an agent">

<pre data-copy data-task>Check the Kora CLI with kora --version and kora demo. Report the version and explain the preview. If the command is missing, suggest a package from https://realkarych.github.io/kora/install/. Ask before installing anything. Do not start a service or use a live model.</pre>

</div>
</div>

`kora --version` prints your installed version. The [latest CLI release](https://github.com/realkarych/kora/releases/latest) may be newer. Check the first lines of `kora demo` against this preview. Example verified with Kora CLI v0.1.3.

```text
Feedback preview. No deployment or agent run.
  M1  My parcel is missing.
  M2  I was charged twice.
  M3  Where is my invoice?
  M4  My shipment is late.
Expect delivery for M1 and M4 and billing for M2 and M3.
```

These four messages and their expected categories are built into Kora. The preview works offline without signing in. Leave off `--run` to keep it that way.

**[Start the CI tutorial](./ci-tutorial.md)** to diagnose a log with `ci_decision`. The [browser example on the overview page](./index.md) needs no CLI. If your team has a server, [sign in to Team](./team.md).

## Python SDK for your project and IDE

Homebrew, APT and archive installs run the CLI in an isolated Python environment. For editor completions, graph compilation and the [async client](./integrations.md), install the SDK in your Python 3.11 or newer project. Run `uv add kora-ai` in the project directory or `pip install kora-ai` in an active virtual environment.

Select that interpreter in your IDE (usually `.venv/bin/python` with uv). Check the `kora` imports in the IDE console. The CLI and server are separate installs.

```python
from kora import Client, Graph, compile_graph
from kora.graph import graph, node
```

## Other packages and updates

### APT on Debian or Ubuntu

On Debian 12 or Ubuntu 24.04 (`amd64` or `arm64`), follow the [APT instructions in the Kora release guide](https://github.com/realkarych/kora/blob/master/design/releases.md#apt) to verify the published 40-character signing key fingerprint, register `kora.sources`, and run `sudo apt install kora`. For a one-time install, download the matching `.deb` and `SHA256SUMS` from [GitHub Releases](https://github.com/realkarych/kora/releases/latest) and verify the package as described in that guide.

### Standalone archives

Choose a [release archive](https://github.com/realkarych/kora/releases/latest) for your OS (`darwin` for macOS, `linux` for Linux) and CPU (`arm64` or `amd64`). Follow the [standalone archive instructions in the Kora release guide](https://github.com/realkarych/kora/blob/master/design/releases.md#standalone-archives) to verify `SHA256SUMS` and unpack into a new private directory per version. macOS archives are not Apple-notarized. Do not disable operating system protections, and build from source instead if you prefer.

### Check for updates

Run `kora update` to check GitHub Releases on demand and print upgrade advice for your installation channel. It changes no files. Stop any personal service with `kora down` and back up state before upgrading as described in [Settings and state](./settings.md#back-up-and-upgrade-sqlite-state).

## Platform support

| Platform | Package channels | Personal local agents | Optional integrations |
| --- | --- | --- | --- |
| Apple silicon Mac (`Darwin arm64`) | Homebrew, archive, source | Claude Code, Codex or Pi | MCP, team auth, GitHub App |
| Intel Mac (`x86_64`, archive label `amd64`) | Homebrew, archive | Claude Code, Codex or Pi | Core CLI, `serve`, PostgreSQL, S3 only |
| Linux (`arm64` or `amd64`, glibc `2.36`+) | Homebrew, APT, archive, `.deb` | Claude Code, Codex or Pi | MCP, team auth, GitHub App |

All release bundles include the CLI, static compiler, CPython, native SQLite, web console assets, and `serve`, PostgreSQL, and S3 support. On Intel macOS, MCP, team authentication, and GitHub App integration are unavailable because the locked `cryptography` wheel is not built for that target.

## <span id="set-up-personal-runs-on-apple-silicon"></span>Set up personal runs on macOS and Linux

<span id="client"></span>For the [CI tutorial](./ci-tutorial.md), sign in to one client, configure the service and match the `harness` in your copy of `graph.py`. Changing the service alone leaves the graph unchanged.

| Client | Start Personal | Value in the graph |
| --- | --- | --- |
| Codex | `kora setup` with Codex on `PATH` | `Harness.CODEX` (downloaded file) |
| [Claude Code](#set-up-claude-code) | `kora setup --claude` | `Harness.CLAUDE` |
| [Pi](#optional-pi-setup) | `kora setup --pi` | `Harness.PI` |

Use a compatible installed client on macOS or Linux. Only the optional `install-agent` downloads require Apple silicon. Stop an existing service with `kora down` before switching primary clients. For Codex run the following.

```sh frame="none"
kora setup
kora doctor --personal
```

By default, `kora setup` starts or reuses a private service on a free port. For a new service it looks for `codex`, `claude` and `pi` on `PATH`, in order, then checks the installer locations.

Use trusted executables, including symlinks and wrappers. Select a path with `--codex PATH`, `--claude PATH`, `--pi PATH` or the corresponding `KORA_PERSONAL_CODEX`, `KORA_PERSONAL_CLAUDE` or `KORA_PERSONAL_PI` variable. Personal execution accepts compatible CLI versions and uses your default model unless the graph specifies one.

The pins used by `install-agent` identify the downloads it verifies. [Team workers](./team-setup.md) require pinned executables and separate provider credentials.

The following optional download is for Apple silicon. Sign in separately and repeat `kora setup` and `kora doctor --personal`.

```sh frame="none"
kora install-agent codex
"$HOME/.local/share/kora/codex/0.179.0/codex" login
```

`kora install-agent codex` verifies both archives and installs Codex and its code mode host together. Personal startup also accepts a standalone Codex executable.

`kora doctor --personal` verifies platform, runtime, binary, and service without launching an agent or checking your Claude or ChatGPT login.

Recompile the copy with `kora compile graph.py --format json`. On the intended service, [check compatibility](./releases.md#check-before-publishing) with `kora preflight graph.py --json`. Confirm `installation.valid=true` and check the reported permissions. This publishes nothing and does not test provider login.

Personal agents can run commands and use the network with your permissions. Once signed in, [return to the CI tutorial](./ci-run.md). You can also try the bundled `feedback` graph. `kora demo --run` starts the service if needed, publishes `feedback` as the default version and sends four synthetic messages using your subscription. Repeating the command brings back the same run by default.

```sh frame="none"
kora demo --run
kora open
```

Expect `delivery` for `M1` and `M4`, and `billing` for `M2` and `M3`. Leave the service running and continue to [Tag support messages](./first-graph.md), or stop it with `kora down` (which keeps your database and credentials).

Leave `KORA_URL`, `KORA_TOKEN`, `KORA_CA_BUNDLE`, and `KORA_MCP_TOKEN` unset in personal mode. The default directory `$HOME/.local/share/kora/personal` works automatically with `setup`, `up`, `down`, `demo`, `run`, `preflight`, `deploy`, `runs`, `result`, `open`, and `doctor --personal`.

Export `KORA_STATE_DIR="$HOME/.local/share/kora/personal"` for other commands such as `kora events`, `kora trace`, or `kora cost`.

If startup fails, read `$HOME/.local/share/kora/personal/service.log` before retrying (the next start clears it) and check [Troubleshooting](./troubleshoot.md). For fixed ports (`kora up` uses `8000` by default), separate state directories, and SQLite upgrades, see [Settings and state](./settings.md).

## Set up Claude Code

Kora verifies the size and SHA-256 of native Claude Code `2.1.302` for Apple silicon before installation. Sign in separately with your Claude subscription. If another harness is running in this state directory, stop it with `kora down` first.

```sh frame="none"
kora install-agent claude
"$HOME/.local/share/kora/claude/2.1.302/claude" auth login
kora setup --claude
kora doctor --personal --claude
```

For a specific executable, use `--claude /absolute/path/to/claude` or set `KORA_PERSONAL_CLAUDE`. Use `kora up --claude` for the default port of 8000. See [Settings](./settings.md) for additional options.

Set `harness=Harness.CLAUDE` on the nodes you want Claude Code to run. To run the bundled example with your subscription, use `kora demo --run --claude`. This starts the service when needed. The [coding guide](./coding.md) explains local tool access and optional MCP servers.

## Optional Pi setup

To run graphs with Pi `1.10.0` and a ChatGPT subscription on Apple silicon, install the verified binary, sign in, confirm the session, and start setup with `--pi`. Run `kora down` first if another harness is already running in the same state directory.

```sh frame="none"
kora install-agent pi
"$HOME/.local/share/kora/pi/1.10.0/pi" auth login openai-codex
"$HOME/.local/share/kora/pi/1.10.0/pi" auth check \
  --provider openai-codex --no-refresh --json
kora setup --pi
```

Expect `ready` and `authType` equal to `oauth` from `auth check`. Verify the service with `kora doctor --personal --pi`. Set `harness=Harness.PI` on the nodes you want Pi to run. `kora demo --run` uses the primary client.

## Install from source

For personal runs on macOS or Linux you can also install a Kora wheel with its `serve` extra via `uv tool install` or `pipx`. From a checkout with the native build prerequisites, use `uv run --extra serve kora setup`. Editable installations without console assets run the API only.

If you develop Kora, you can build the full personal installation for Apple silicon from a Git checkout. Install these pinned tools on `PATH` first.

- `git` and Xcode Command Line Tools (`xcode-select --install`, which provides `clang` and `/usr/bin/patch`).
- [`uv`](https://docs.astral.sh/uv/getting-started/installation/) for locked Python packages and Python `3.11.18` from [`.python-version`](https://github.com/realkarych/kora/blob/master/.python-version).
- [Node.js](https://nodejs.org/) exact version `24.24.0` from [`web/.node-version`](https://github.com/realkarych/kora/blob/master/web/.node-version) (`>=24.24.0 <25` in [`web/package.json`](https://github.com/realkarych/kora/blob/master/web/package.json)).
- [`pnpm`](https://pnpm.io/installation) `12.29.0` from [`web/package.json`](https://github.com/realkarych/kora/blob/master/web/package.json).

Check your environment.

```sh frame="none"
uname -sm
git --version
xcrun --sdk macosx --find clang
uv --version
node --version
pnpm --version
```

Expect `Darwin arm64`, a path to `clang`, Node `v24.24.0`, and `pnpm` `12.29.0`.

Clone into `$HOME/src/kora` and install into a new prefix directory (`$HOME/.local/share/kora/app`) with [`scripts/install_personal.sh`](https://github.com/realkarych/kora/blob/master/scripts/install_personal.sh). The script creates the target with mode `0700` and refuses to overwrite an existing directory, so pick a fresh directory name when upgrading.

```sh frame="none"
mkdir -p "$HOME/src"
git clone https://github.com/realkarych/kora.git "$HOME/src/kora"
cd "$HOME/src/kora"
scripts/install_personal.sh "$HOME/.local/share/kora/app"
export PATH="$HOME/.local/share/kora/app/bin:$PATH"
kora --version
```

Add `export PATH="$HOME/.local/share/kora/app/bin:$PATH"` to your shell profile so `kora` stays on `PATH` in new terminals. To build offline from a populated local `pnpm` store, export `KORA_BUILD_OFFLINE=1` before running the script. Once `kora --version` succeeds, continue to [personal setup](#set-up-personal-runs-on-macos-and-linux).

## Offline compiler on macOS or Linux

If you installed a Kora package on macOS or Linux, you can run `kora compile` directly without cloning the repository.

To build just the offline compiler from source, you need `git` and [`uv`](https://docs.astral.sh/uv/getting-started/installation/). You do not need Claude Code, Codex, Pi, Node, `pnpm`, or a C compiler.

Clone into `$HOME/src/kora`, sync the Python dependencies without building the web UI, and compile [`examples/walking-skeleton/graph.py`](https://github.com/realkarych/kora/blob/master/examples/walking-skeleton/graph.py).

```sh frame="none"
mkdir -p "$HOME/src"
git clone https://github.com/realkarych/kora.git "$HOME/src/kora"
cd "$HOME/src/kora"
uv sync --locked --no-dev --no-install-project --inexact
PYTHONPATH=src uv run --no-sync python -m kora compile \
  examples/walking-skeleton/graph.py --format json
```

Compilation reads Python statically without executing it and prints JSON IR for `agent`, `gate`, and `approve`.

In VS Code with Pylance, open the folder containing your graph and run **Python: Select Interpreter**.

- If you installed the Kora wheel, select that environment’s interpreter. For the personal source install, use `$HOME/.local/share/kora/app/bin/python`. No extra path is needed.
- For the offline compiler setup above, select `$HOME/src/kora/.venv/bin/python`. With `--no-install-project`, uv installs only the dependencies. `PYTHONPATH=src` applies only to the compile command.

In the second case, if your graph is outside the checkout, add the absolute path to the checkout’s `src` directory in the graph workspace’s `.vscode/settings.json`. Replace `/Users/alex` with your home directory.

```json
{
  "python.analysis.extraPaths": ["/Users/alex/src/kora/src"]
}
```

Continue to [Tag support messages](./first-graph.md) to write and compile your own graph.
