---
title: "Personal settings, state, and upgrades"
description: "Configure personal Kora environment variables, separate state directories, foreground kora api serving, and in-place SQLite upgrades."
sidebar: { label: "Settings and state" }
---

If `kora runs` fails with a missing URL error while `kora run` works, the cause is Kora's client lookup order. Only `up`, `run`, and `down` fall back to `$HOME/.local/share/kora/personal` automatically. Other commands need `KORA_STATE_DIR`, `--state-dir`, or explicit `KORA_URL` and `KORA_TOKEN`.

## How commands choose a service

Kora checks connection settings in this order.

1. When both `KORA_URL` and `KORA_TOKEN` are set, they take precedence over `KORA_STATE_DIR` and the default directory. Leave both unset when working with `kora up`.
2. When both are unset, `--state-dir` or `KORA_STATE_DIR` selects a managed personal state directory and defaults the namespace to `default`.
3. Only `kora up`, `kora run`, and `kora down` use `$HOME/.local/share/kora/personal` without `KORA_STATE_DIR`.

Export `KORA_STATE_DIR` once per shell before running read or management commands such as `kora runs`, `kora cost`, `kora cancel`, or `kora schedule`.

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
```

Commands that accept `--state-dir` directly are `up`, `down`, `run`, `deploy`, `set-default`, `launchable-graphs`, `trigger`, `events`, `trace`, `result`, and `open`. Commands without `--state-dir` (`runs`, `cost`, `inputs`, `artifacts`, `artifact`, `lineage`, `cancel`, `session`, `schedule`, `webhook`, `eval compare`) require `KORA_STATE_DIR` or `KORA_URL` with `KORA_TOKEN`.

## Separate state directories and ports

`kora up` starts or reuses a background personal service on `127.0.0.1` (default port `8000`, or `--port 0` for a free port). It uses Codex by default, resolving `codex` on `PATH` or taking an absolute regular binary path from `--codex` or `KORA_PERSONAL_CODEX`. Pass `--pi` (default path `$HOME/.local/share/kora/pi/1.10.0/pi`) or `KORA_PERSONAL_PI` to run Pi. Passing both Codex and Pi selectors exits with code `78`.

To run Codex and Pi side by side, or to keep test runs out of your main history, give the second service its own `--state-dir` and `--port`.

```sh
kora up --pi --state-dir "$HOME/.local/share/kora/pi-personal" --port 8001
```

Confirm that stdout prints port `8001` and the new state directory. To switch harnesses inside one state directory, stop the service first with `kora down`.

Kora checks that every managed state directory is owned by your user with mode `0700` on directories and `0600` on files. Inside the directory, `.kora-data` stores `kora.db` and `artifacts`, `credentials` stores the one-time `KORA_TOKEN` and `KORA_MCP_TOKEN`, `service.log` collects JSON logs (truncated on the next `kora up`), and `runtime.json` tracks the running PID, port, and harness.

Keep state directories outside Git repositories and agent workspaces. Use `KORA_TOKEN` in your CLI shell, pass only `KORA_MCP_TOKEN` to local MCP clients, and keep personal ChatGPT logins (`~/.codex`, `~/.pi/agent/auth.json`) separate from team API keys.

## Run kora api in the foreground

Use `kora api` directly when you want foreground process control, `KORA_API_CONSOLE=0` to turn off the web console, HTTPS on `127.0.0.1`, or [local webhooks](./webhooks.md).

Run this parenthesized block in an interactive terminal with job control so `exec` makes `kora api` the process group leader (`PID = PGID`). Keep `$base/manual` outside Git. On first start, Kora prints `KORA_TOKEN` and `KORA_MCP_TOKEN` to stdout once and refuses closed, read-only, or `/dev/null` stdout.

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

When a newer Kora release requires a newer database schema, startup refuses to open `.kora-data/kora.db`. Never copy a live SQLite database while Kora is running. First install the new release into a fresh prefix (`$HOME/.local/share/kora/app-new`), then run this subshell to stop that exact state directory, create a unique private backup under `umask 077`, and upgrade `.kora-data/kora.db` in place.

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

If `kora down` fails, `set -eu` stops immediately before any copy runs. On success, stderr prints the upgraded SQLite path and stdout prints the new revision. Start the service with the new `kora` binary and verify an unexpired run with `kora result "$run_id" --json`.

That backup preserves files for inspection, and cannot restore readable artifact results if filesystem or inode identities change. The local artifact store checks the canonical path, filesystem identity, device, owner, and inode of `.kora-data/artifacts`, plus the original inode of `artifacts/control.sqlite`. Copying files to another path or replacing `control.sqlite` with identical bytes causes `API011` on `kora result`, even when `kora runs` still lists history. Always upgrade in place, never edit manifests or recreate `control.sqlite`, and check [`design/data.md`](https://github.com/realkarych/kora/blob/master/design/data.md#personal-sqlite-backups-and-upgrades) or [Troubleshooting](./troubleshoot.md) if a restore fails.
