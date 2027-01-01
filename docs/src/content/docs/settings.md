---
title: "Personal settings, state, and upgrades"
description: "Configure personal Kora environment variables, separate state directories, foreground kora api serving, and in-place SQLite upgrades."
sidebar: { label: "Settings and state" }
---

If `kora cost` or `kora events` fails with a missing URL error while `kora run` and `kora runs` work, the cause is Kora's connection lookup order. Only a subset of commands use `$HOME/.local/share/kora/personal` by default. Other API commands need `KORA_STATE_DIR`, `--state-dir`, or explicit `KORA_URL` and `KORA_TOKEN`.

## How commands choose a service

For API commands, Kora resolves the target in this order.

1. If `KORA_URL` or `KORA_TOKEN` is set in the environment, Kora requires both variables and ignores `KORA_STATE_DIR` and the default directory. Even one blank value disables personal fallback and exits with code `78`.
2. With neither `KORA_URL` nor `KORA_TOKEN`, `--state-dir` or `KORA_STATE_DIR` selects an existing personal profile and defaults the namespace to `default`.
3. With no URL, token, or explicit profile, `deploy`, `preflight`, `runs`, `result`, `eval review`, and `open` auto-discover `$HOME/.local/share/kora/personal` only when `KORA_CA_BUNDLE` and `KORA_MCP_TOKEN` are unset and the namespace is unset or `default`. `kora run PATH` still defaults to that personal directory even if only `KORA_CA_BUNDLE` or `KORA_MCP_TOKEN` is set.

Local lifecycle commands have separate rules. `kora up` and `kora down` manage a local directory only, and `kora demo` without `--run` runs offline. `kora setup` and `kora demo --run` refuse any of `KORA_URL`, `KORA_TOKEN`, `KORA_CA_BUNDLE`, or `KORA_MCP_TOKEN` or a non-`default` namespace with exit code `78`. `kora doctor --personal` reports a failed service check and exits `1` in that case.

To switch back to personal mode, unset the four remote variables and restore the default namespace. This affects only the current shell.

```sh
unset KORA_URL KORA_TOKEN KORA_CA_BUNDLE KORA_MCP_TOKEN KORA_NAMESPACE
```

Export `KORA_STATE_DIR` once per shell before running other read or management commands such as `kora events`, `kora trace`, `kora cost`, `kora cancel`, or `kora schedule`.

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
```

Commands that accept `--state-dir` directly are `setup`, `up`, `down`, `demo`, `run`, `preflight`, `deploy`, `runs`, `runs resolve`, `runs signal`, `set-default`, `launchable-graphs`, `trigger`, `events`, `trace`, `result`, `actions`, `poll`, `extensions`, `secrets`, `open`, and `doctor --personal`. Commands without `--state-dir` (such as `cost`, `inputs`, `artifacts`, `artifact`, `lineage`, `cancel`, `session`, `schedule`, `webhook`, and `eval compare`) require `KORA_STATE_DIR` or `KORA_URL` with `KORA_TOKEN`.

## Separate state directories and ports

`kora setup` and `kora up` start or reuse a Personal service on `127.0.0.1`. By default, `kora setup` picks a free port (`--port 0`) and `kora up` uses port `8000`. A graph can mix all three clients. Combining primary client flags exits with code `78`.

| Harness | Start command | Explicit binary path | Fallback after `PATH` |
| --- | --- | --- | --- |
| Codex (first on PATH) | `kora up` | `--codex` or `KORA_PERSONAL_CODEX` | `$HOME/.local/share/kora/codex/0.179.0/` |
| Claude Code | `kora up --claude` | `--claude PATH` or `KORA_PERSONAL_CLAUDE` | `$HOME/.local/share/kora/claude/2.1.302/claude` |
| Pi | `kora up --pi` | `--pi PATH` or `KORA_PERSONAL_PI` | `$HOME/.local/share/kora/pi/1.10.0/pi` |

Personal discovers each client on `PATH` at startup, then checks the fallback locations above. Set any combination of the three environment variables for trusted paths. Symlinks and wrappers work. One command-line selector chooses the primary client for the demo and optional judge. An explicit flag wins, followed by environment variables and then discovery, in Codex, Claude Code, Pi order.

These discovery rules apply to Personal. A [Team local worker](./team-setup.md) verifies pinned binaries when preparing an agent attempt.

To keep test runs out of your main history, give a second service its own `--state-dir` and `--port`.

```sh
kora up --pi --state-dir "$HOME/.local/share/kora/pi-personal" --port 8001
```

Confirm port `8001` and the new directory on stdout. Run `kora down` before changing the primary client, executable paths or service settings.

For [trusted Git projects](./coding.md), the service reads `KORA_REPOSITORIES` when it starts. Commands from any personal agent run on your machine with your user account's access. After changing that variable, stop the service with `kora down` targeting the same state directory, then restart it with `kora up` using the same options.

Kora checks that every managed state directory is owned by your user with mode `0700` on directories and `0600` on files. Inside the directory, `.kora-data` stores `kora.db` and `artifacts`, `credentials` stores the one-time `KORA_TOKEN` and `KORA_MCP_TOKEN`, `service.log` collects JSON logs (truncated when a new personal service starts, preserved when `kora setup` or `kora up` reuses a running one), and `runtime.json` tracks the running PID, port, and primary harness.

Keep state directories outside Git repositories and agent workspaces. Use `KORA_TOKEN` in your CLI shell and pass only `KORA_MCP_TOKEN` to local MCP clients. Keep personal Claude and ChatGPT profiles (`~/.claude`, `~/.codex`, `~/.pi/agent/auth.json`) separate from team API keys.

## Choose a judge

On `master` after v0.1.3, [AI judge](./improve.md#set-up-an-ai-judge) starts off for each operator and graph version. Enabling the service makes the switch available. The operator still selects what to send.

- In Personal, stop your service with `kora down` and restart with `KORA_PERSONAL_JUDGE=1 kora setup` and the usual client selector. The primary client uses your subscription and retains its local permissions. Enable it only on a trusted installation.
- In Team, ask the administrator which destination and data classes the namespace allows. For a configured judge worker, `step_output` and `step_input` are separate grants. For the HTTPS adapter, `KORA_REVIEW_JUDGE_STEP_DATA` accepts `none` (default), `output`, `input` or `both`. Use one installation mode. See [judge configuration](https://github.com/realkarych/kora/blob/master/design/evaluators-and-judge.md#step-data-permissions).

On `master` after v0.1.3, the Personal judge gets one call of up to 30 seconds. Kora accepts a verdict only if the client reports at most 32,768 tokens in total, including at most 512 output tokens. Each selected step source must fit in 2,048 UTF-8 bytes including its JSON wrapper. Kora checks the quotes and never retries the call automatically.

The server allows up to 35 seconds for a review that calls this judge. The local Console waits up to 40 seconds when you select a Personal judge. For `assess` on `127.0.0.1` over HTTP or HTTPS, the CLI and MCP default to 40 seconds unless you set `judge=false`. Local Personal and Team services can share this address. The server enforces the judge limits for each service independently. Remote HTTPS requests still default to 15 seconds. In the Python client, an explicit request timeout overrides either default. If your client stops waiting, check the saved review before retrying with the same key.

## Run kora api in the foreground

Use `kora api` directly when you want foreground process control, `KORA_API_CONSOLE=0` to turn off the web console, HTTPS on `127.0.0.1`, or [local webhooks](./webhooks.md).

Run this parenthesized block in an interactive terminal with job control so `exec` makes `kora api` the process group leader (`PID = PGID`). Keep `$base/manual` outside Git. On first start, Kora prints `KORA_TOKEN` and `KORA_MCP_TOKEN` to stdout once and refuses closed, read-only, or `/dev/null` stdout. The block uses the source-install executable (`"$base/app/bin/kora"`) and the `kora install-agent codex` location (`"$base/codex/0.179.0/codex"`). For Claude Code, replace the `KORA_PERSONAL_CODEX` assignment below with `KORA_PERSONAL_CLAUDE` and the executable path to `claude`. On a package install, replace `"$base/app/bin/kora"` with `kora` or your package's absolute `kora` path.

```sh
(
  set -eu
  umask 077
  base="$HOME/.local/share/kora"
  mkdir -p -m 700 "$base/manual"
  cd "$base/manual"
  if [ -s credentials ]; then
    output="$(mktemp ./startup.XXXXXX)"
  else
    output="credentials"
  fi
  KORA_PERSONAL_CODEX="$base/codex/0.179.0/codex" \
    exec "$base/app/bin/kora" api --port 8000 >"$output"
)
```

Wait for `api.serving_bound` on stderr and confirm `credentials` has two token lines. If the first start fails before writing tokens, `credentials` stays empty and the next run recreates it cleanly. Once `credentials` is nonempty, later starts write to a fresh `startup.*` file and leave `credentials` untouched. Press Ctrl-C to stop.

## Back up and upgrade SQLite state

Check for newer published releases on demand with `kora update`. It changes no files and, once a public stable release is published, prints upgrade advice for your install channel (`brew upgrade realkarych/tap/kora`, `sudo apt update && sudo apt install --only-upgrade kora`, or a link to download and verify a release archive). For source installs, build into a fresh prefix directory.

When a newer Kora release requires a newer database schema, startup refuses to open `.kora-data/kora.db`. Never copy a live SQLite database while Kora is running. First upgrade Kora (or install a new source build into `$HOME/.local/share/kora/app-new`), then run this subshell to stop that exact state directory, create a unique private backup under `umask 077`, and upgrade `.kora-data/kora.db` in place. Replace `"$HOME/.local/share/kora/app-new/bin/kora"` with `kora` if you upgraded via Homebrew or APT.

```sh
(
  set -eu
  umask 077
  state="$HOME/.local/share/kora/personal"
  kora down --state-dir "$state"
  backup="$(mktemp -d "$HOME/.local/share/kora/personal-backup.XXXXXX")"
  cp -pR "$state/." "$backup/"
  printf 'Private backup in %s\n' "$backup"
  cd "$state"
  test -f .kora-data/kora.db
  KORA_DATABASE_URL="sqlite+aiosqlite:///.kora-data/kora.db" \
    "$HOME/.local/share/kora/app-new/bin/kora" db upgrade
)
```

If `kora down` fails, `set -eu` stops immediately before any copy runs. On success, stderr prints the upgraded SQLite path and stdout prints the new revision. Start the service with `kora setup` or `kora up`, verify with `kora --version` and `kora doctor --personal`, and check an unexpired run with `kora result "$run_id" --json`. A software downgrade cannot reverse a schema change.

That backup preserves files for inspection, and cannot restore readable artifact results if filesystem or inode identities change. The local artifact store checks the canonical path, filesystem identity, device, owner, and inode of `.kora-data/artifacts`, plus the original inode of `artifacts/control.sqlite`. Copying files to another path or replacing `control.sqlite` with identical bytes causes `API011` on `kora result`, even when `kora runs` still lists history. Always upgrade in place, never edit manifests or recreate `control.sqlite`, and check [`design/data.md`](https://github.com/realkarych/kora/blob/master/design/data.md#personal-sqlite-backups-and-upgrades) or [Troubleshooting](./troubleshoot.md) if a restore fails.
