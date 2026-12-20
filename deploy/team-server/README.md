# Decoupled Team Server Deployment

This directory packages the decoupled `kora serve-team` control plane and `kora worker` runtime images alongside PostgreSQL 16 and RustFS object storage. It is separate from the isolated integration test harness in [`deploy/team/`](../team/).

## Image Profile and Pinned Artifacts

Both runtime targets build on `ubuntu:24.04` (glibc 2.39) with `x86_64` CPython 3.11.18 and run as non-root UID/GID `10001:10001` with a read-only root filesystem, dropped Linux capabilities, and `no-new-privileges:true`. This matches the candidate profile checked by [`_linux_serving_barrier.py`](../../src/kora/api/_linux_serving_barrier.py).

All base images and downloaded build archives are pinned by SHA-256 digests already recorded in the repository (`deploy/team/Dockerfile`, `deploy/team/compose.yaml`, `tests/plugins/harness/claude/contained.py`, and `scripts/ci/acquire.py`).

- `serve-team` installs `kora[serve,team,postgres,s3,cel]` without the `build` group.
- `worker` installs only the base `kora` wheel and excludes `obstore`, `asyncpg`, `uvicorn`, `cryptography`, and `common-expression-language`.
- Neither runtime image contains `uv`, `node`, `pnpm`, a compiler, or build caches.

## Network Isolation

The Compose stack enforces three networks:

- `data` (`internal: true`): `postgres`, `objects`, `bucket-init`, and `serve-team`. No database or S3 host ports are published.
- `worker` (`internal: true`): `serve-team` (port `8444`) and `worker` only. `worker` has zero access to `postgres` or `objects` and receives zero `KORA_DATABASE_URL`, `KORA_TEAM_S3_*`, or `AWS_*` variables.
- `edge`: `serve-team` only, publishing port `8443` on `127.0.0.1` by default.

## Bootstrap Steps

1. Copy `.env.example` to `.env` (never commit `.env`), set strong random values for `POSTGRES_PASSWORD` (use URL-safe alphanumeric/hex characters such as `openssl rand -hex 24` since it is embedded in `KORA_DATABASE_URL`), `KORA_TEAM_S3_ACCESS_KEY_ID`, `KORA_TEAM_S3_SECRET_ACCESS_KEY`, `KORA_TEAM_S3_STORE_ID` (64 lowercase hex characters), and `KORA_WORKER_TOKEN`.
2. Provision an unencrypted TLS certificate/key pair (`server.crt`, `server.key`) with SAN entries covering both `KORA_TEAM_HTTPS_ORIGIN` and `serve-team`, plus the verifying CA certificate (`ca.crt`). Make the mounted files readable by UID/GID `10001:10001`.
3. Build the images from this directory:

   ```sh
   docker compose --env-file .env build
   ```

4. Load `.env` into your shell (so `${KORA_TEAM_NAMESPACE:-default}`, `${KORA_WORKER_ID:-worker-1}`, and `${KORA_WORKER_RUNTIME:-local}` expand cleanly), start PostgreSQL and RustFS, initialize the versioned bucket, apply migrations, bootstrap the team namespace and first admin identity, and issue a worker token before starting `serve-team`:

   ```sh
   set -a && . ./.env && set +a
   docker compose --env-file .env up -d --wait postgres objects
   docker compose --env-file .env run --rm bucket-init
   docker compose --env-file .env run --rm --no-deps serve-team db upgrade
   docker compose --env-file .env run --rm --no-deps serve-team db bootstrap-team --namespace "${KORA_TEAM_NAMESPACE:-default}" --issuer "<oidc-issuer>" --subject "<admin-subject>"
   docker compose --env-file .env run --rm --no-deps serve-team db issue-worker-token --worker-id "${KORA_WORKER_ID:-worker-1}" --namespace "${KORA_TEAM_NAMESPACE:-default}" --runtime "${KORA_WORKER_RUNTIME:-local}"
   ```

5. Start the team server:

   ```sh
   docker compose --env-file .env up -d --wait serve-team
   ```

Protect the single-display token printed by `kora db issue-worker-token` and pass it to the worker via `KORA_WORKER_TOKEN` (use `--rotate` to rotate an existing token).

## TLS and Object Storage Notes

- `serve-team` requires TLS 1.2+ and refuses encrypted private keys, missing files, or plain HTTP origins.
- By default, `docker-compose.yml` provisions the bundled internal RustFS `objects` service and pins `bucket-init` to `http://objects:9000` on the internal `data` network. To use an external TLS-terminated S3 service instead, add a Compose override file that removes `objects` and `bucket-init` from `serve-team.depends_on`, disables `objects` and `bucket-init` (for example with `profiles: ["local-s3"]`), sets `KORA_TEAM_S3_ENDPOINT` to your `https://` URL, sets `KORA_TEAM_S3_ALLOW_HTTP=0`, and ensures `serve-team` can reach the S3 endpoint over `edge`.
- Both the `Dockerfile` default `HEALTHCHECK` (port `8443`) and the Compose healthcheck (ports `8443` and `8444`) are TCP-only listener probes. They verify that the sockets are bound and accepting connections, not that TLS handshakes or HTTP `GET /healthz` succeed, and each probe causes a periodic TLS disconnect/handshake-abort event in server logs. If you replace the probe with an HTTPS `GET /healthz` check against `127.0.0.1`, include `IP:127.0.0.1` in `server.crt`'s SANs, verify against `/etc/kora/tls/ca.crt`, and send a `Host` header matching `KORA_TEAM_HTTPS_ORIGIN` without `https://` when OIDC is enabled (`console.correct_host` enforces that header on browser-authenticated apps).
- `/staging` is mounted as a persistent Docker volume (`staging_data`) rather than `tmpfs`, matching the ext4 staging requirement documented in [`design/verification.md`](../../design/verification.md#isolated-team-storage-on-linux).
- Mount optional OIDC variables (`KORA_TEAM_OIDC_ISSUER`, `KORA_TEAM_OIDC_CLIENT_ID`, `KORA_TEAM_OIDC_AUTH_ENDPOINT`, `KORA_TEAM_OIDC_TOKEN_ENDPOINT`, `KORA_TEAM_OIDC_PUBLIC_KEY_FILE`) as a complete group; omit them all when running without browser sign-in. Partial groups fail closed at startup.

## Backup and Recovery

- Back up PostgreSQL using `pg_dump` against the `postgres` service inside the private `data` network.
- Back up versioned S3 objects (including object version IDs and `KORA_TEAM_S3_STORE_ID`) together with the database backup so `ContentRef` version pins remain valid after restore.
- Keep TLS private keys, `.env`, and S3/database credentials in your secret manager, never in image layers or version control.

## Current Honest Limitations

- **`kora worker` exit 78 (`worker_runtime_unavailable`)**: The installed `kora worker` CLI validates environment variables, TLS CA bundle, and absence of DB/S3 credentials, then intentionally fails closed with exit code `78` (`worker_runtime_unavailable`) until an approved runtime executor is wired into the CLI distribution. The Compose service uses `restart: "no"` to avoid crash loops.
- **`KORA_TEAM_WORKER_*` binding**: Configuring `KORA_TEAM_WORKER_ID`, `KORA_TEAM_WORKER_INCARNATION_ID`, or `KORA_TEAM_WORKER_EXECUTION_DOMAIN_ID` on `serve-team` requires supplying a qualified `prepare_request` callable through the composition root. Those variables are intentionally omitted from the default Compose environment.
- **Live Linux x86_64 Docker verification pending**: The container build, `serve-team` startup against live PostgreSQL + RustFS, `seccomp`/`prctl` serving-barrier behavior, `postgres` `cap_drop`/`cap_add` entrypoint compatibility, and `objects` non-root/capability compatibility have not yet been executed on a Linux x86_64 Docker Engine in this branch.
