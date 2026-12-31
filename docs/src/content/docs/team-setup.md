---
title: "Self-hosted team setup"
description: "Start the Team HTTPS server and local worker with Compose, configure OIDC, connect Claude Code, Codex or Pi and enable graph accounts."
sidebar: { label: "Team setup" }
---

These steps require a Git checkout of Kora under `$HOME/src/kora` for the check script and Docker Compose files, even if you installed the `kora` CLI from a package.

`deploy/team/check.sh` runs a disposable local check of PostgreSQL and versioned S3 storage, then deletes its containers and volumes. `deploy/team-server/` runs the persistent HTTPS team API (`kora serve-team`) with PostgreSQL 16 and RustFS (or external S3) so you can test migrations, TLS health checks, OIDC sign-in, `kora admin` roles, and graph releases.

[`deploy/team-server/docker-compose.yml`](https://github.com/realkarych/kora/blob/master/deploy/team-server/docker-compose.yml) starts `kora worker --runtime local` in its own container. The worker registers over verified HTTPS, polls for work and runs built-in transforms and `feedback_report`. Add a dedicated Claude Code, Codex or Pi installation for agent steps. A separate Docker runtime is optional.

If you use [feedback reports](./nodes.md#fixed-feedback-report-command), upgrade the server first and then all local workers before adding new topics to the schema.

## Test Team locally with SQLite

For a disposable loopback test without OIDC, create the [local IP certificate](./webhooks.md) first. Use two fresh shells without Kora or cloud credentials. In the first, create a new private directory outside Git. Leave the server running. The placeholder issuer initializes the test identity only.

```sh
(
  set -eu
  umask 077
  mkdir "$HOME/kora-team-test"
  cd "$HOME/kora-team-test"
  mkdir objects
  export KORA_DATABASE_URL=sqlite+aiosqlite:///team.db
  export KORA_TEAM_STORAGE_DIR="$PWD/objects"
  export KORA_TEAM_TLS_CERT_FILE="$HOME/kora-local-tls/cert.pem"
  export KORA_TEAM_TLS_KEY_FILE="$HOME/kora-local-tls/key.pem"
  export KORA_TEAM_HTTPS_ORIGIN=https://127.0.0.1:8443
  export KORA_TEAM_WORKER_ID=worker-1
  export KORA_TEAM_WORKER_EXECUTION_DOMAIN_ID=domain_example
  openssl rand -hex 16 > incarnation
  export KORA_TEAM_WORKER_INCARNATION_ID="$(cat incarnation)"
  kora db upgrade
  kora db bootstrap-team --namespace default \
    --issuer https://oidc.example.invalid --subject local-test
  kora db issue-worker-token --worker-id worker-1 --namespace default \
    --runtime local > worker-token
  exec kora serve-team --host 127.0.0.1 --port 8443 --namespace default
)
```

In the second shell, verify HTTPS and poll once. The worker needs its own service token. Keep database and storage credentials out of its environment.

```sh
(
  set -eu
  umask 077
  cd "$HOME/kora-team-test"
  export KORA_URL=https://127.0.0.1:8443
  export KORA_CA_BUNDLE="$HOME/kora-local-tls/cert.pem"
  export KORA_WORKER_ID=worker-1
  export KORA_WORKER_EXECUTION_DOMAIN_ID=domain_example
  export KORA_WORKER_INCARNATION_ID="$(cat incarnation)"
  export KORA_WORKER_STATE_DIR="$PWD/worker"
  export KORA_WORKER_TOKEN="$(cat worker-token)"
  curl -fsS --cacert "$KORA_CA_BUNDLE" "$KORA_URL/healthz"
  kora worker --runtime local --once
)
```

An empty queue gives `completed=0`. Stop the server with Ctrl-C. Use a fresh matching incarnation ID for each new worker process. This checks registration only. User sign-in requires OIDC and a separate worker port. When preparing an agent attempt the local worker checks the binary against its `.sha256` file, including for an explicit executable path. An empty poll cannot verify that pin.

## Run the disposable storage check

Run [`deploy/team/check.sh`](https://github.com/realkarych/kora/blob/master/deploy/team/check.sh) on Linux (or Docker Desktop's Linux VM) with Bash, OpenSSL, Docker Compose, BuildKit, ext4-backed volumes, and network access for pinned base images and wheels.

```sh
cd "$HOME/src/kora"
bash deploy/team/check.sh
```

The script builds the Kora wheel inside a container and starts internal PostgreSQL and RustFS containers with disposable keys. It checks migrations, versioned S3 copies, restarts, and cross-namespace or missing-transcript refusals, then removes its temporary containers, network, and volumes.

## Start the team server Compose stack

The stack in [`deploy/team-server/`](https://github.com/realkarych/kora/blob/master/deploy/team-server/README.md) keeps `postgres` and `objects` on an internal `data` network, places `worker` on an internal `worker` network without database or S3 credentials, and publishes only `serve-team` on `127.0.0.1:8443`.

### Step 1 Create .env and TLS files

Copy [`deploy/team-server/.env.example`](https://github.com/realkarych/kora/blob/master/deploy/team-server/.env.example) to a private `.env` inside `deploy/team-server/`. Replace every placeholder with random values (`openssl rand -hex 24` for `POSTGRES_PASSWORD`, random S3 keys, 64 lowercase hex characters for `KORA_TEAM_S3_STORE_ID`, and a placeholder `KORA_WORKER_TOKEN` for Compose validation). Never put user CLI or MCP tokens in `.env`.

Keep `KORA_WORKER_RUNTIME=local` and choose `KORA_WORKER_HARNESS=codex`, `pi` or `claude`. Use a stable `KORA_WORKER_EXECUTION_DOMAIN_ID` for this worker volume. Generate a fresh `KORA_WORKER_INCARNATION_ID` with `openssl rand -hex 16` whenever you replace the worker process. Compose passes the same binding to the server, so recreate both services together.

Choose the worker's internal `KORA_URL` in `.env`.

| Setup | Worker URL | User access |
| --- | --- | --- |
| Default, without OIDC | `https://serve-team:8443` | Worker registration and health checks. No browser sign-in. |
| With OIDC | `https://serve-team:8444` | Users and webhooks connect to `KORA_TEAM_HTTPS_ORIGIN` on the primary listener. |

For browser access, add a Compose override that passes `KORA_TEAM_OIDC_ISSUER`, `KORA_TEAM_OIDC_CLIENT_ID`, `KORA_TEAM_OIDC_AUTH_ENDPOINT`, `KORA_TEAM_OIDC_TOKEN_ENDPOINT` and `KORA_TEAM_OIDC_PUBLIC_KEY_FILE` to `serve-team`. Mount the provider's RSA public key read-only at that path. A partial configuration prevents startup. To create identities, add the admin's exact identity to `KORA_TEAM_INSTANCE_ADMIN` as JSON, for example `[{"issuer":"https://oidc.example.invalid","subject":"admin-sub"}]`.

Put an unencrypted TLS certificate (`server.crt`), key (`server.key`), and issuing CA (`ca.crt`) in `deploy/team-server/tls/`, readable by UID/GID `10001:10001`. Include both the `KORA_TEAM_HTTPS_ORIGIN` hostname and `DNS:serve-team` in SANs. Keep `.env` and `tls/server.key` outside Git and container images.

The worker mounts `/etc/machine-id` by default. On a host without that file, run `openssl rand -hex 16 > ./tls/machine-id` once in the deployment directory, allow UID 10001 to read it and set `KORA_WORKER_MACHINE_ID_HOST_PATH=./tls/machine-id`. Use persistent ext4-backed storage for worker state and staging.

### Step 2 Build, migrate and bootstrap

Run these commands from `$HOME/src/kora/deploy/team-server` on a new installation. Substitute the bootstrap admin's exact OIDC issuer and subject.

```sh
cd "$HOME/src/kora/deploy/team-server"
admin_issuer="https://oidc.example.invalid"
admin_subject="replace-with-admin-subject"
docker compose --env-file .env build
docker compose --env-file .env up -d --wait postgres objects
docker compose --env-file .env run --rm bucket-init
docker compose --env-file .env run --rm --no-deps serve-team db upgrade
docker compose --env-file .env run --rm --no-deps serve-team db bootstrap-team \
  --namespace default --issuer "$admin_issuer" --subject "$admin_subject"
```

### Step 3 Issue the service token and start the worker

Issue a service token for the worker ID, namespace and runtime in `.env`. The example uses `worker-1`, `default` and `local`. The command prints the value once. Save it outside Git and use `--rotate` only when intentionally replacing an existing token.

```sh
(
  set -eu
  umask 077
  secrets="$HOME/.local/share/kora/team-secrets"
  mkdir -p -m 700 "$secrets"
  token_file="$(mktemp "$secrets/worker-1.XXXXXX")"
  cd "$HOME/src/kora/deploy/team-server"
  docker compose --env-file .env run --rm -T --no-deps serve-team \
    db issue-worker-token --worker-id worker-1 --namespace default --runtime local \
    >"$token_file"
  printf 'Saved worker token to %s\n' "$token_file"
)
```

Replace the temporary `KORA_WORKER_TOKEN` in your private `.env` with the saved value. Keep database and S3 credentials out of the worker environment.

```sh
docker compose --env-file .env up -d --wait serve-team worker
docker compose --env-file .env logs --tail 30 serve-team worker
```

Check that `GET /healthz` succeeds and the server logs `engine.worker.registered`. The worker should stay up polling for work. If it exits with code `78`, check the worker URL and CA, matching IDs, private state directory and credential isolation. The local runtime requires no Docker socket or `--docker-config`.

Outside Compose, set each pair of variables to the same value on the server and the worker.

| Worker variable | Server variable |
| --- | --- |
| `KORA_WORKER_ID` | `KORA_TEAM_WORKER_ID` |
| `KORA_WORKER_INCARNATION_ID` | `KORA_TEAM_WORKER_INCARNATION_ID` |
| `KORA_WORKER_EXECUTION_DOMAIN_ID` | `KORA_TEAM_WORKER_EXECUTION_DOMAIN_ID` |

Set `KORA_URL` to the reachable worker HTTPS endpoint using a hostname on the certificate, supply `KORA_CA_BUNDLE` for a private CA and run `kora worker --runtime local` with the service token in `KORA_WORKER_TOKEN`. With OIDC, configure a dedicated `--worker-port` on the server.

### Step 4 Add teammates and enable graph accounts

Sign in directly with OIDC as the instance admin. Under **Your session → Access tokens** choose **Create CLI token**, then **Copy token**. Connect a separate terminal to the public HTTPS origin as shown in [Team use](./team.md). Use the published name of your graph in place of `support_topic`.

**`kora admin members set` replaces all six grants in that namespace at once.** Omitting an existing flag clears that grant. Always run `kora admin members list` first and pass every flag the user should keep alongside any new ones.

```sh
kora admin identities create \
  --issuer "https://oidc.example.invalid" \
  --subject "replace-with-teammate-subject" --json
owner_id="replace-with-returned-owner-id"
kora admin members list --namespace default --json
kora admin members set "$owner_id" --namespace default \
  --viewer --operator --transcripts --json
kora admin account set support_topic --namespace default --enabled --json
```

Have the teammate verify access with `kora session --json`. Revoke access later with `kora admin identities set "$owner_id" --disabled --json` or `kora admin tokens revoke "$token_id" --json`.

## Run Claude Code, Codex or Pi on the local worker

The standard local HTTPS worker handles one attempt at a time. A long task can delay another run. For a waiting agent, check **Events**, dependencies, the graph account and worker registration. Look up the original run before trying again.

The Team profile pins the model. Codex and Pi use `gpt-5.4`, Pi uses `low` effort, and Claude Code uses `claude-sonnet-5-5`. Omit `model` and `effort` in graphs for this profile. Confirm model access on the selected account before starting. For Git work, arrange a [private patch handoff](./coding.md#patch) with the worker operator first.

Use a dedicated worker account for trusted jobs. In a Compose override, set `KORA_WORKER_AGENT_DIR` on the worker and mount that private directory read-only. It must belong to UID 10001 with mode `0700`. Supply a dedicated provider key in `api-key` and the pinned Linux amd64 executables for Claude Code 2.1.302 (`claude`), Codex 0.179.0 (`codex` and `codex-code-mode-host`) or Pi 1.10.0 (`pi`). Give each binary a sibling `<binary>.sha256` containing its trusted lowercase SHA-256 digest. Protect the key and digest files with mode `0600`.

For Claude Code, use an Anthropic API key in `api-key`. Compose sets `KORA_TEAM_WORKER_HARNESS=claude` on the server when you select `KORA_WORKER_HARNESS=claude`. For a standalone worker, you can also select Claude with `kora worker --runtime local --claude`. Set `KORA_WORKER_EXECUTABLE` to override the executable path or use `KORA_PERSONAL_CLAUDE` as a fallback. Use an absolute path and keep `claude.sha256` and `api-key` in the private worker directory. Each attempt gets a fresh profile. The worker does not use your personal Claude login.

The default worker network is internal. Follow the [worker-only Compose override](https://github.com/realkarych/kora/blob/master/deploy/team-server/README.md#run-agents) to allow restricted provider access. Configure [trusted projects](./coding.md) on both services and [webhook keys](./webhooks.md) only on the server. Start a graph with an agent and a transform, then verify the saved result, attempt trace and usage in the [console](./console.md).

### <span id="patch-storage"></span>Keep a copy of Git patches

On `master` after v0.1.3, a local Team worker reports the size, base commit and SHA-256 of each new Git patch. By default the file stays on the worker. To let teammates [download a copy](./coding.md#team-patches), set `KORA_TEAM_STORE_PATCHES=1` on `serve-team` or in the Compose `.env` file. First finish active work, migrate the database and update the server, then update all local workers. Restart the server with the new setting. Existing attempts keep their original storage choice.

**Review access before enabling storage.** Everyone with Viewer and Transcripts in the namespace can download the full patch. It can contain secrets, binary data and new files. Protect the database and its backups. Budget up to 8 MiB per successful Git attempt.

Set the value to `0` after draining work and restart the server to stop saving new copies. Existing copies expire at the earlier of the run's transcript and artifact deadlines, normally 30 days after the run finishes. Clean up files on the worker and downloaded copies separately.

## External S3, Docker workers, and backups

- **External S3 and staging.** Override Compose to disable `objects` and `bucket-init` (and remove them from `serve-team.depends_on`), set `KORA_TEAM_S3_ENDPOINT` to your `https://` URL, and set `KORA_TEAM_S3_ALLOW_HTTP=0`. Mount `/staging` on a persistent ext4 volume (`staging_data`). `tmpfs` fails local staging checks.
- **Commit reviews.** On a Linux OIDC server with Git `2.43+` and `prlimit` on `PATH`, set `KORA_TEAM_REVIEW_REPOSITORIES` to a JSON map of repo names to read-only local bare Git paths (see [`design/architecture.md`](https://github.com/realkarych/kora/blob/master/design/architecture.md#opting-in-to-commit-reviews)).
- **Docker worker.** For the separate single-agent Claude Code, Codex or Pi Docker profile set `KORA_TEAM_DOCKER_CONFIG` to an absolute path on the server. Run `kora worker --runtime docker --docker-config /path/worker.json` with a matching copy on the Linux worker. Set `attach_stdio` to `true` for native sessions. This requires Engine API 1.45, cgroup v2 with memory and PID controllers, and a preloaded digest-pinned image. Keep the Engine socket off the server and out of the bundled Compose containers. See [Docker worker requirements](https://github.com/realkarych/kora/blob/master/design/architecture.md#opting-in-to-a-docker-worker).
- **Backups.** Back up PostgreSQL (`pg_dump` over the `data` network) together with versioned S3 objects, their version IDs, and `KORA_TEAM_S3_STORE_ID` so stored `ContentRef` pins stay valid after restore.
