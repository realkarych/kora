---
title: "Self-hosted team setup"
description: "Run the disposable PostgreSQL and S3 storage check, start the team HTTPS server Compose stack, and configure admin roles safely."
sidebar: { label: "Team setup" }
---

These steps require a Git checkout of Kora under `$HOME/src/kora` for the check script and Docker Compose files, even if you installed the `kora` CLI from a package.

`deploy/team/check.sh` runs a disposable local check of PostgreSQL and versioned S3 storage, then deletes its containers and volumes. `deploy/team-server/` runs the persistent HTTPS team API (`kora serve-team`) with PostgreSQL 16 and RustFS (or external S3) so you can test migrations, TLS health checks, OIDC sign-in, `kora admin` roles, and graph releases.

The bundled Compose `worker` container does not run team jobs. `kora worker` starts only when given both `--runtime docker` and `--docker-config /path/to/worker.json`. Because `deploy/team-server/docker-compose.yml` passes `--runtime local` without `--docker-config` and mounts no Docker socket, that container checks its HTTPS settings and exits with code `78` (`worker_runtime_unavailable`). Stock `kora serve-team` admits local worker bindings only and has no CLI switch for live team Codex or Pi execution or Git PR creation.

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

When running without OIDC, change `KORA_URL` to `https://serve-team:8443`. Add your first admin's exact OIDC identity to `KORA_TEAM_INSTANCE_ADMIN` as JSON (`[{"issuer":"https://oidc.example.invalid","subject":"admin-sub"}]`).

Put an unencrypted TLS certificate (`server.crt`), key (`server.key`), and issuing CA (`ca.crt`) in `deploy/team-server/tls/`, readable by UID/GID `10001:10001`. Include both the `KORA_TEAM_HTTPS_ORIGIN` hostname and `DNS:serve-team` in SANs. Keep `.env` and `tls/server.key` outside Git and container images.

### Step 2 Build, migrate, bootstrap, and start

Run these commands from `$HOME/src/kora/deploy/team-server`, substituting your bootstrap admin's OIDC issuer and subject. You do not need to issue a worker token for API-only testing.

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
docker compose --env-file .env up -d --wait serve-team
```

Confirm `serve-team` passes its HTTPS `GET /healthz` probe (`{"status":"ok"}`). Without OIDC configured, `/` and `/console/session` return `404`. To enable browser sign-in, add a Compose override with all five OIDC variables (`KORA_TEAM_OIDC_ISSUER`, `KORA_TEAM_OIDC_CLIENT_ID`, `KORA_TEAM_OIDC_AUTH_ENDPOINT`, `KORA_TEAM_OIDC_TOKEN_ENDPOINT`, `KORA_TEAM_OIDC_PUBLIC_KEY_FILE`) and mount the RSA public key read-only. Partial OIDC settings refuse startup.

### Step 3 Add teammates and enable graph accounts

Sign in through OIDC as the instance admin, mint a CLI token via `POST /api/v1/auth/tokens`, and load `KORA_TOKEN` into your terminal without shell history as shown in [Team use](./team.md).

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

## Issue a worker token outside Git

Only run `db issue-worker-token` when provisioning a separate worker. Store the token in a private directory outside your Git checkout with `umask 077` before redirection. Do not pass `--rotate` unless you intend to replace an existing worker token, because `db issue-worker-token` prints the value once.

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

Pass the saved value to the worker's `KORA_WORKER_TOKEN` environment variable and keep the file outside Git.

## External S3, Docker workers, and backups

- **External S3 and staging.** Override Compose to disable `objects` and `bucket-init` (and remove them from `serve-team.depends_on`), set `KORA_TEAM_S3_ENDPOINT` to your `https://` URL, and set `KORA_TEAM_S3_ALLOW_HTTP=0`. Mount `/staging` on a persistent ext4 volume (`staging_data`). `tmpfs` fails local staging checks.
- **Commit reviews.** On a Linux OIDC server with Git `2.43+` and `prlimit` on `PATH`, set `KORA_TEAM_REVIEW_REPOSITORIES` to a JSON map of repo names to read-only local bare Git paths (see [`design/architecture.md`](https://github.com/realkarych/kora/blob/master/design/architecture.md#opting-in-to-commit-reviews)).
- **Docker worker config.** Running `kora worker --runtime docker --docker-config /path/worker.json` requires Linux with Docker Engine API 1.45, cgroup v2 (`memory` and `pids`), a preloaded digest-pinned image, and matching server binding. `kora worker` refuses startup if `KORA_DATABASE_URL`, `KORA_TEAM_S3_ACCESS_KEY_ID`, `KORA_TEAM_S3_SECRET_ACCESS_KEY`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, or `AWS_SESSION_TOKEN` are set in its environment. See [`design/architecture.md`](https://github.com/realkarych/kora/blob/master/design/architecture.md#opting-in-to-a-docker-worker).
- **Backups.** Back up PostgreSQL (`pg_dump` over the `data` network) together with versioned S3 objects, their version IDs, and `KORA_TEAM_S3_STORE_ID` so stored `ContentRef` pins stay valid after restore.
