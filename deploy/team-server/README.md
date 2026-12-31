# Decoupled Team Server Deployment

This stack runs `kora serve-team` and a single `kora worker --runtime local` with PostgreSQL 16 and RustFS object storage. Both images use the same wheel. The worker registers and polls over verified HTTPS. It can run built-in transforms and feedback reports immediately. Add a [dedicated team harness](#run-agents) for agent steps. Use the OIDC override for browser sign-in and user API access. See also the [storage integration harness](../team/).

For a synthetic OIDC stand, the installation owner can [protect one graph and stage prompt candidates](../../design/interfaces.md#stage-a-team-release-candidate). Supply `KORA_TEAM_GRAPH_PROTECTION` only to the server through a trusted override. Removing the variable leaves an existing protection in force. Use the documented deactivation command to resume ordinary publication.

## Image Profile and Pinned Artifacts

Both runtime targets build on `ubuntu:24.04` (glibc 2.39) with `x86_64` CPython 3.11.18 and run as non-root UID/GID `10001:10001` with a read-only root filesystem, dropped Linux capabilities, and `no-new-privileges:true`. This matches the candidate profile checked by [`_linux_serving_barrier.py`](../../src/kora/api/_linux_serving_barrier.py).

All base images and downloaded build archives are pinned by SHA-256 digests already recorded in the repository (`deploy/team/Dockerfile`, `deploy/team/compose.yaml`, `tests/plugins/harness/claude/contained.py`, and `scripts/ci/acquire.py`).

- `serve-team` installs `kora[serve,team,postgres,s3,cel]` without the `build` group.
- `worker` installs only the base `kora` wheel and excludes `obstore`, `asyncpg`, `uvicorn`, `cryptography`, and `common-expression-language`.
- Neither runtime image contains `uv`, `node`, `pnpm`, a compiler, or build caches.

## Network Isolation

The Compose stack enforces three networks:

- `data` (`internal: true`): `postgres`, `objects`, `bucket-init`, and `serve-team`. No database or S3 host ports are published.
- The internal `worker` network connects only `serve-team` and `worker`. The default `KORA_URL=https://serve-team:8443` uses the primary listener. With OIDC enabled set `KORA_URL=https://serve-team:8444` for the dedicated worker listener. Only the server receives database and object storage credentials.
- `edge`: `serve-team` only, publishing port `8443` on `127.0.0.1` by default.

## Bootstrap Steps

1. Copy `.env.example` to a private `.env`. Set `KORA_WORKER_INCARNATION_ID` to a fresh identifier such as the output of `openssl rand -hex 16`. Keep `KORA_WORKER_EXECUTION_DOMAIN_ID` stable for this worker volume. Both containers receive the same binding. Use a new incarnation whenever replacing the worker process and recreate the server with that binding. Set strong random values for `POSTGRES_PASSWORD` (use URL-safe alphanumeric/hex characters such as `openssl rand -hex 24` since it is embedded in `KORA_DATABASE_URL`), `KORA_TEAM_S3_ACCESS_KEY_ID`, `KORA_TEAM_S3_SECRET_ACCESS_KEY`, `KORA_TEAM_S3_STORE_ID` (64 lowercase hex characters), and a temporary `KORA_WORKER_TOKEN` for Compose validation. Only the token issued in step 4 can authenticate the worker.
2. Under `./tls/`, provision an unencrypted TLS certificate/key pair (`server.crt`, `server.key`) and the issuing CA bundle (`ca.crt`). Include the hostname from `KORA_TEAM_HTTPS_ORIGIN` and `serve-team` in the server certificate’s subject alternative names (SANs). For the example origin, use `DNS:team.example.invalid` and `DNS:serve-team`. Use an IP SAN for a literal IP origin. Make the mounted files readable by UID/GID `10001:10001`.
   The worker needs a readable machine ID. The Linux default is `/etc/machine-id`. On hosts without that file, generate a stable, private installation ID once with `openssl rand -hex 16 > ./tls/machine-id` and set `KORA_WORKER_MACHINE_ID_HOST_PATH=./tls/machine-id`. Ensure UID 10001 can read the file. The worker volume must support the same local filesystem checks as staging.

3. Build the images from this directory.

   ```sh
   docker compose --env-file .env build
   ```

4. Start PostgreSQL and RustFS, initialize the versioned bucket, apply migrations, bootstrap the first admin and issue a worker token. Replace the issuer and subject with the admin’s OIDC identity. Match the namespace, worker ID and runtime to `KORA_TEAM_NAMESPACE`, `KORA_WORKER_ID` and `KORA_WORKER_RUNTIME` in `.env`. The commands use the example values.

   ```sh
   docker compose --env-file .env up -d --wait postgres objects
   docker compose --env-file .env run --rm bucket-init
   docker compose --env-file .env run --rm --no-deps serve-team db upgrade
   docker compose --env-file .env run --rm --no-deps serve-team db bootstrap-team --namespace default --issuer "<oidc-issuer>" --subject "<admin-subject>"
   docker compose --env-file .env run --rm --no-deps serve-team db issue-worker-token --worker-id worker-1 --namespace default --runtime local
   ```

   `db bootstrap-team` grants namespace administration. Only instance admins can create new identities. Add the caller’s OIDC `issuer` and `subject` to the `KORA_TEAM_INSTANCE_ADMIN` JSON array in `.env` before starting `serve-team`, for example `[{"issuer":"<oidc-issuer>","subject":"<admin-subject>"}]`. A namespace admin without this entry receives HTTP 403 (`API005`) when creating an identity.

5. Put the issued value in `KORA_WORKER_TOKEN` in the private `.env` and start both services. Check the server log for `engine.worker.registered` and confirm that the worker stays up.

   ```sh
   docker compose --env-file .env up -d --wait serve-team worker
   docker compose --env-file .env logs --tail 20 serve-team worker
   ```

Protect stdout when running `kora db issue-worker-token`. The command prints the token once. Pass it to the worker via `KORA_WORKER_TOKEN`. If stdout is closed, read-only or redirected to `/dev/null`, Kora refuses issuance or rotation before changing the token. If output fails after the change commits, use `--rotate` with a working private destination and update the worker with the new token.

## Grant a colleague access

With [OIDC configured](#tls-and-object-storage-notes), sign in directly as the bootstrap administrator. From that same-origin session, send `POST /api/v1/auth/tokens` with `Content-Type: application/json`, body `{"purpose":"cli"}`, the session cookies and `X-CSRF-Token` matching the `__Host-kora_csrf` cookie. Omit bearer authorization.

In a separate CLI shell, set `KORA_URL` to the user-facing HTTPS origin and supply the one-time `token` from the 201 response as described in [Team sign-in](../../design/trust.md#team-sign-in). Keep user tokens out of logs, Compose and the worker.

For a new colleague, an instance admin runs `kora admin identities create --issuer "$issuer" --subject "$subject" --json` with the colleague’s exact OIDC identity. Set `owner_id` to the returned owner ID. For an existing member, find the ID in the membership list.

**Each `members set` replaces all six grants for that owner in the namespace.** As a namespace admin, check `kora admin members list --namespace default --json` first. If the member has Viewer and Operator and needs transcripts too, repeat all three flags.

```sh
kora admin members set "$owner_id" --namespace default --viewer --operator --transcripts --json
kora admin members list --namespace default --json
```

This leaves Editor, Admin and approve off. Passing only `--transcripts` would also clear Viewer and Operator. Have the colleague run `kora session --json` with their own CLI token. Only namespaces with Viewer appear. Check the transcripts flag there and verify the full grant set in the admin list.

## HTTPS health check

The image and Compose run the same `GET /healthz` probe. Compose mounts the CA bundle from `KORA_CA_BUNDLE_HOST_PATH` read-only in both containers. When running the server image directly, mount it at `/etc/kora/tls/ca.crt` too.

The probe connects to `127.0.0.1:8443` inside the container. It verifies the certificate against the origin hostname and sends the exact origin authority as `Host`, including any explicit port. For example, `https://team.example.invalid:18443` uses `team.example.invalid` for TLS and `team.example.invalid:18443` for `Host`. This works without public DNS or a loopback SAN.

When both OIDC and `KORA_TEAM_WORKER_PORT` are configured, the probe also checks the dedicated worker listener using the `serve-team` SAN and, in Compose, `Host: serve-team:8444`. Each listener must return HTTP 200 with `{"status":"ok"}`. This checks the HTTPS application only. It does not exercise sign-in, worker execution or ongoing storage availability.

If `/healthz` returns 200 but both `/` and `/console/session` return 404, check the OIDC configuration of the running `serve-team` container. The default stack leaves those browser routes unmounted. With OIDC configured, `/` redirects to `/console/session` and the session page offers sign-in.

## TLS and Object Storage Notes

- `serve-team` requires TLS 1.2+ and refuses encrypted private keys, missing files, or plain HTTP origins.
- By default, `docker-compose.yml` provisions the bundled internal RustFS `objects` service and pins `bucket-init` to `http://objects:9000` on the internal `data` network. To use an external TLS-terminated S3 service instead, add a Compose override file that removes `objects` and `bucket-init` from `serve-team.depends_on`, disables `objects` and `bucket-init` (for example with `profiles: ["local-s3"]`), sets `KORA_TEAM_S3_ENDPOINT` to your `https://` URL, sets `KORA_TEAM_S3_ALLOW_HTTP=0`, and ensures `serve-team` can reach the S3 endpoint over `edge`.
- `/staging` is mounted as a persistent Docker volume (`staging_data`) rather than `tmpfs`, matching the ext4 staging requirement documented in [`design/verification.md`](../../design/verification.md#isolated-team-storage-on-linux).
- To enable browser sign-in, use a Compose override to pass the OIDC variables to `serve-team` and mount its public key file read-only. Setting variables only in `.env` does not add them to the service. Supply the variables (`KORA_TEAM_OIDC_ISSUER`, `KORA_TEAM_OIDC_CLIENT_ID`, `KORA_TEAM_OIDC_AUTH_ENDPOINT`, `KORA_TEAM_OIDC_TOKEN_ENDPOINT`, `KORA_TEAM_OIDC_PUBLIC_KEY_FILE`) as a complete group; omit them all when running without browser sign-in. Partial groups fail closed at startup.

## Run agents

Choose `KORA_WORKER_HARNESS=codex`, `pi` or `claude` in `.env`. Provision an operator-controlled directory on local storage owned by UID 10001 with mode 0700. Place a dedicated provider key in a private file named `api-key`. For Claude Code 2.1.302 supply the native Linux amd64 `claude` executable and an Anthropic key. Codex and Pi use an OpenAI key. For Codex 0.179.0 supply the Linux amd64 `codex` and `codex-code-mode-host` executables. For Pi 1.10.0 supply the native `pi` executable. Pin each binary with a private sibling file named `<binary>.sha256` containing the trusted lowercase SHA-256 hex digest alone. Use mode 0600 for the key and digests. The worker verifies each private copy before launch. Keep personal profiles and general host credentials outside the container.

Add a worker-only override such as the following after configuring a trusted, restricted outbound network for the provider. The base worker network has no Internet access. Keep the data network isolated. Use this local runtime only for trusted jobs on a dedicated worker. Agent tools can read files available to their operating system user.

```yaml
services:
  worker:
    environment:
      KORA_WORKER_AGENT_DIR: /opt/kora-agent
    volumes:
      - type: bind
        source: /srv/kora-agent
        target: /opt/kora-agent
        read_only: true
    networks:
      - worker
      - provider
networks:
  provider:
    external: true
    name: kora-provider
```

With OIDC, deploy a graph and enable its namespace graph account. Run it and inspect the result, cost and attempt trace with a user token that has transcript access. The server and worker share no writable directory. The worker keeps the closure registry, private scratch space and retained worktrees under `/worker`. For repository work, pass `KORA_TEAM_REPOSITORIES` to both services with the same repository keys, commit pins and MCP grants. Include the absolute path to a trusted Git checkout on the worker and mount the checkout with the access Git needs to manage worktrees. The server needs only the pins. See the [worker contract](../../design/interfaces.md) for details. Webhook key files belong on the server only.

### Share Git patches with teammates

The local worker records the base commit, size and SHA-256 for each new successful Git attempt. The server stores only this metadata by default. With OIDC, a Viewer can find these records under **Git patches** in the run or with `kora patches run_ID --namespace default`. Zero bytes means no changes.

To keep a downloadable copy, first check that everyone with Viewer and transcript access may see the entire diff, including new files and any secrets in them. Protect the database and its backups accordingly. Drain active work, set `KORA_TEAM_STORE_PATCHES=1` in the server stack's private `.env` and recreate `serve-team`. Use matching server and local worker versions. Leave the setting off while upgrading. Earlier attempts cannot upload retroactively.

The worker sends at most 8 MiB of patch bytes per successful Git attempt. The server stores them in the metadata database. Download from the run or follow the [CLI and verification steps](../../docs/src/content/docs/coding.md#patch). Kora never applies a downloaded patch. Returning the setting to `0` after draining affects future attempts. Existing copies expire at the earlier of the run's transcript and artifact deadlines. The worker's private file, downloaded copies and backups need separate cleanup.

## Backup and Recovery

- Back up PostgreSQL using `pg_dump` against the `postgres` service inside the private `data` network.
- Back up versioned S3 objects (including object version IDs and `KORA_TEAM_S3_STORE_ID`) together with the database backup so `ContentRef` version pins remain valid after restore.
- Keep TLS private keys, `.env`, and S3/database credentials in your secret manager, never in image layers or version control.

## Verification and limitations

- The [HTTPS integration test](../../tests/team_authorization/test_team_local_worker.py) drives the installed CLI against a TLS listener with offline Claude Code, Codex and Pi protocol peers. Provider traffic, credentials, sandbox support and repository access require qualification in the target environment.
- For a separate Linux [Docker worker](../../design/architecture.md#opting-in-to-a-docker-worker), set `KORA_TEAM_DOCKER_CONFIG` on the server and supply the matching configuration to that worker with `--runtime docker --docker-config`. Keep the Engine socket outside the bundled containers. The Docker binding retains the qualified single-agent Claude Code, Codex or Pi profile.
- Docker Desktop on Apple silicon ran PostgreSQL and RustFS on Linux arm64 and built the `linux/amd64` server and worker images under emulation. Migration, bootstrap, token issuance and HTTPS health checks passed with the bundled capability settings. The worker registered on the primary listener without OIDC and on the dedicated listener with OIDC configured. A graph using transforms and an offline Pi peer produced a stored result and API-key usage through PostgreSQL and RustFS. Native Linux x86_64, external OIDC sign-in and the separate `seccomp`/`prctl` serving barrier remain unverified by this check.
