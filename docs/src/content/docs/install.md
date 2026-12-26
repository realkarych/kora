---
title: "Install Kora"
description: "Install Kora on an Apple silicon Mac with pinned Codex or Pi, or set up the offline compiler on macOS and Linux."
sidebar: { label: "Install" }
---

Pick the path that fits your machine.

- **Run graphs locally on an Apple silicon Mac** (`Darwin arm64`) with a ChatGPT subscription through Codex `0.179.0` or Pi `1.10.0`. Follow the sections below.
- **Compile and validate graphs offline on macOS or Linux** without Node, `pnpm`, Xcode, or a model login. Skip straight to [Offline compiler on macOS or Linux](#offline-compiler-on-macos-or-linux).

## Mac prerequisites

Local execution installs from a Git checkout on Apple silicon macOS (`Darwin arm64`). Install these tools on `PATH` first.

- `git` and Xcode Command Line Tools (`xcode-select --install`, which provides `clang` and `/usr/bin/patch`).
- [`uv`](https://docs.astral.sh/uv/getting-started/installation/) for locked Python packages and Python `3.11.18` from [`.python-version`](https://github.com/realkarych/kora/blob/master/.python-version).
- [Node.js](https://nodejs.org/) exact version `24.24.0` from [`web/.node-version`](https://github.com/realkarych/kora/blob/master/web/.node-version) (`>=24.24.0 <25` in [`web/package.json`](https://github.com/realkarych/kora/blob/master/web/package.json)).
- [`pnpm`](https://pnpm.io/installation) `12.29.0` from [`web/package.json`](https://github.com/realkarych/kora/blob/master/web/package.json).

Check your environment.

```sh
uname -sm
git --version
xcrun --sdk macosx --find clang
uv --version
node --version
pnpm --version
```

Expect `Darwin arm64`, a path to `clang`, Node `v24.24.0`, and `pnpm` `12.29.0`.

## Clone and install the CLI

Clone into `$HOME/src/kora` and install into a new prefix directory (`$HOME/.local/share/kora/app`) with [`scripts/install_personal.sh`](https://github.com/realkarych/kora/blob/master/scripts/install_personal.sh). The script creates the target with mode `0700` and refuses to overwrite an existing directory, so pick a fresh directory name when upgrading.

```sh
mkdir -p "$HOME/src"
git clone https://github.com/realkarych/kora.git "$HOME/src/kora"
cd "$HOME/src/kora"
scripts/install_personal.sh "$HOME/.local/share/kora/app"
export PATH="$HOME/.local/share/kora/app/bin:$PATH"
kora --version
```

Add `export PATH="$HOME/.local/share/kora/app/bin:$PATH"` to your shell profile so `kora` stays on `PATH` in new terminals. To build offline from a populated local `pnpm` store, export `KORA_BUILD_OFFLINE=1` before running the script.

## Install and sign in to Codex

Kora pins `codex-aarch64-apple-darwin` from the [Codex 0.179.0 release](https://github.com/openai/codex/releases/tag/rust-v0.179.0) and checks its SHA-256 digest on startup and before every turn.

Download the archive, verify both archive and extracted binary digests, and install into a new private directory (`mkdir -m 700` refuses to overwrite an existing install).

```sh
(
  set -eu
  umask 077
  work="$(mktemp -d)"
  trap 'rm -rf "$work"' EXIT
  cd "$work"
  archive="codex-aarch64-apple-darwin.tar.gz"
  curl -fLO "https://github.com/openai/codex/releases/download/rust-v0.179.0/$archive"
  echo "284f2bc9c57035c21502ccbec64ffee0f3b10f869f84c639b2cfaf636c9bfb60  $archive" | shasum -a 256 -c -
  tar -xzf "$archive"
  echo "dff4bebb18d09865a49a8175b4872cbeebeef752e60cdce0d061fa94ad5ab7bf  codex-aarch64-apple-darwin" | shasum -a 256 -c -
  target="$HOME/.local/share/kora/codex/0.179.0"
  mkdir -p "$(dirname "$target")"
  mkdir -m 700 "$target"
  install -m 500 codex-aarch64-apple-darwin "$target/codex"
)
```

Sign in with your ChatGPT account outside the subshell so credentials are saved in `~/.codex`.

```sh
"$HOME/.local/share/kora/codex/0.179.0/codex" login
```

## Start the local service

Start the loopback service with the absolute path to the installed Codex binary.

```sh
kora up --codex "$HOME/.local/share/kora/codex/0.179.0/codex"
```

On success, Kora prints the bound URL and private state directory.

```text
Started at http://127.0.0.1:8000 (namespace default)
State directory /Users/you/.local/share/kora/personal
Run a graph with kora run graph.py --param KEY=JSON.
Stop the service with kora down.
```

Leave the service running and continue to [Your first graph](./first-graph.md). If `kora up` fails, read `$HOME/.local/share/kora/personal/service.log` before retrying (the next start truncates it) and check [Troubleshooting](./troubleshoot.md).

Leave `KORA_URL` and `KORA_TOKEN` unset when targeting the local service. Only `up`, `run`, and `down` use `$HOME/.local/share/kora/personal` automatically, so export `KORA_STATE_DIR="$HOME/.local/share/kora/personal"` in shells where you run read commands like `kora runs` or `kora cost`. Stop the service with `kora down`. For custom ports, multiple state directories, database upgrades, and backups, see [Settings and state](./settings.md).

## Optional Pi setup

To run graphs with Pi and a ChatGPT subscription, download `pi-darwin-arm64.tar.gz` from the [Pi 1.10.0 release](https://github.com/earendil-works/pi/releases/tag/v1.10.0), verify both archive and extracted `pi/pi` digests, and install into `$HOME/.local/share/kora/pi/1.10.0`.

```sh
(
  set -eu
  umask 077
  work="$(mktemp -d)"
  trap 'rm -rf "$work"' EXIT
  cd "$work"
  archive="pi-darwin-arm64.tar.gz"
  curl -fLO "https://github.com/earendil-works/pi/releases/download/v1.10.0/$archive"
  echo "f62b267c3f5a47b5cf2c560f883b599f530be1729e5a33b4df4769e9b32b1f8f  $archive" | shasum -a 256 -c -
  tar -xzf "$archive"
  echo "853d4f2c3669741e9f801e2ab2946746123df5991ec258e2d4bb3ec65c41dfde  pi/pi" | shasum -a 256 -c -
  target="$HOME/.local/share/kora/pi/1.10.0"
  mkdir -p "$(dirname "$target")"
  mkdir -m 700 "$target"
  install -m 500 pi/pi "$target/pi"
)
```

Sign in and verify the provider session outside the subshell.

```sh
"$HOME/.local/share/kora/pi/1.10.0/pi" auth login openai-codex
"$HOME/.local/share/kora/pi/1.10.0/pi" auth check --provider openai-codex --no-refresh --json
```

Expect `ready` and `authType` equal to `oauth`. Start the service with `kora up --pi` (run `kora down` first if Codex is running in the same state directory) and set `harness="pi"` on every agent in your graphs.

## Offline compiler on macOS or Linux

Compiling and validating graphs requires only `git` and [`uv`](https://docs.astral.sh/uv/getting-started/installation/). You do not need Codex, Pi, Node, `pnpm`, or a C compiler.

Clone into `$HOME/src/kora`, sync the Python dependencies without building the web UI, and compile [`examples/walking-skeleton/graph.py`](https://github.com/realkarych/kora/blob/master/examples/walking-skeleton/graph.py).

```sh
mkdir -p "$HOME/src"
git clone https://github.com/realkarych/kora.git "$HOME/src/kora"
cd "$HOME/src/kora"
uv sync --locked --no-dev --no-install-project --inexact
PYTHONPATH=src uv run --no-sync python -m kora compile \
  examples/walking-skeleton/graph.py --format json
```

Compilation reads Python statically without executing it and prints JSON IR for `agent`, `gate`, and `approve`. Continue to [Your first graph](./first-graph.md) to write and compile your own graph.
