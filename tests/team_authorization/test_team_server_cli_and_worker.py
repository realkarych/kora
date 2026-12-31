import asyncio
import datetime
import ipaddress
import json
import secrets
import socket
import sqlite3
import ssl
import subprocess
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from fastapi import FastAPI
from fastapi.routing import APIRoute
from sqlalchemy import update
from starlette.types import ASGIApp
from typer.testing import CliRunner

from kora.__main__ import compose_application
from kora.api.agent_execution import AgentExecution
from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.exchange import ApiExchange
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.graph_services import GraphServices, deployment_selection
from kora.api.routes import RouteName
from kora.api.serving import ApiServer, ServingSignals
from kora.api.team_admin_routes import INSTANCE_ADMIN_ENV
from kora.api.team_routes import TeamRoutes
from kora.api.worker_agent_http import WorkerAgentHttpRoute
from kora.client import ApiError, KoraClient
from kora.client.team_http_worker import WORKER_AUTH_VARIABLE, TeamHttpWorkerClient
from kora.conformance.capture import Capture
from kora.db.attempt_patches import read_patches
from kora.db.connection import (
    Database,
    DatabaseSettings,
    Dialect,
    read_database_settings,
)
from kora.db.identifiers import IdentifierGenerator
from kora.db.migrations import upgrade_database
from kora.db.standalone_worker import team_worker_authority_current
from kora.db.tables import api_token, namespace, run
from kora.db.team_bootstrap import bootstrap_team, issue_worker_token
from kora.engine.locks import TransitionLocks
from kora.models.first_agent import prepare_team_request
from kora.models.graphs import OpaqueObject
from kora.models.run_result import RunResult
from kora.models.team_http_worker import (
    WORKER_AGENT_COMPLETE_PATH,
    WORKER_AGENT_SEAL_PATH,
    WorkerAgentResultPayload,
)
from kora.models.worker_claims import WorkerClaim
from kora.models.worker_usage import AcceptedUsageReport, UsageReport
from kora.observability import ProcessDiagnostics
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.plugins.harness.codex.personal_result import (
    PersonalResult,
    prepare_agent_artifacts,
)
from kora.protocols.identity import ProcessIdentity
from kora.protocols.worker_heartbeats import HeartbeatResponse, WorkerHeartbeat
from kora.standalone.agent_artifacts import AgentArtifacts
from kora.standalone.team_authentication import team_routes
from kora.standalone.team_harness import TeamHarness
from kora.standalone.team_http_worker_loop import (
    EXIT_CONFIGURATION as WORKER_EXIT_CONFIG,
)
from kora.standalone.team_http_worker_loop import (
    FORBIDDEN_WORKER_ENV,
    HttpWorkerConfigError,
    TeamHttpWorkerLoop,
    WorkerExecutionOutcome,
    read_http_worker_settings,
    run_worker_command,
)
from kora.standalone.team_server import (
    EXIT_SOFTWARE as SERVER_EXIT_SOFTWARE,
)
from kora.standalone.team_server import (
    TEAM_ORIGIN_ENV,
    TEAM_STORE_PATCHES_ENV,
    TEAM_TLS_CERT_ENV,
    TEAM_TLS_KEY_ENV,
    TEAM_WORKER_DOMAIN_ENV,
    TEAM_WORKER_HARNESS_ENV,
    TEAM_WORKER_ID_ENV,
    TEAM_WORKER_INCARNATION_ENV,
    TeamServerConfigError,
    TeamServerController,
    TeamWorkerBindingSettings,
    build_team_server_apps,
    build_team_tls_context,
    open_team_server,
    read_team_server_settings,
    serve_team_async,
    verify_team_database,
)
from kora.standalone.team_storage import (
    S3_ACCESS_KEY_ENV,
    S3_ALLOW_HTTP_ENV,
    S3_BUCKET_ENV,
    S3_ENDPOINT_ENV,
    S3_SIGNING_KEY_ENV,
    S3_STORE_ID_ENV,
    STORAGE_DIR_ENV,
    TeamStorageConfigError,
    open_team_artifacts,
    read_team_storage_settings,
)
from kora.standalone.team_worker import TeamTurn
from tests.api.claim_support import BEARER
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, lifespan, storage_dir
from tests.api.test_console_sessions import ORIGIN
from tests.cel_eval.isolated import isolated_owner
from tests.db.seed import START, Seeder
from tests.db.test_attempt_patches import save_bytes, seed_patch_scope
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import ISSUER, SUBJECT, client, signer
from tests.support.output_bindings import publication_binding
from tests.support.parameter_bindings import parameter_binding
from tests.team_authorization.test_team_worker import ANSWER, TeamCase, case

__all__ = [
    "api_capture",
    "case",
    "client",
    "preparer",
    "signer",
    "storage_dir",
]


@dataclass(frozen=True, slots=True)
class TlsMaterial:
    ca_bundle: Path
    cert_file: Path
    key_file: Path
    encrypted_key_file: Path


def write_tls_material(directory: Path) -> TlsMaterial:
    now = datetime.datetime.now(datetime.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "kora test root")])
    ca_ski = x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key())
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(ca_ski, critical=False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )
    server_key = ec.generate_private_key(ec.SECP256R1())
    server_cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")]))
        .issuer_name(ca_name)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_ski),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    ca_bundle = directory / "ca.pem"
    cert_file = directory / "cert.pem"
    key_file = directory / "key.pem"
    encrypted_key_file = directory / "encrypted_key.pem"
    ca_bundle.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    cert_file.write_bytes(server_cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        server_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    encrypted_key_file.write_bytes(
        server_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(b"test-passphrase"),
        )
    )
    return TlsMaterial(ca_bundle, cert_file, key_file, encrypted_key_file)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _base_server_env(tmp_path: Path, tls: TlsMaterial, port: int) -> dict[str, str]:
    db_path = tmp_path / "team.sqlite"
    staging = tmp_path / "staging"
    return {
        "KORA_DATABASE_URL": f"sqlite+aiosqlite:///{db_path}",
        STORAGE_DIR_ENV: str(staging),
        TEAM_ORIGIN_ENV: f"https://127.0.0.1:{port}",
        TEAM_TLS_CERT_ENV: str(tls.cert_file),
        TEAM_TLS_KEY_ENV: str(tls.key_file),
    }


@dataclass
class _FixtureExecutor:
    team_case: TeamCase
    stop_during_run: asyncio.Event | None = None
    called: int = 0
    registry: Path | None = None

    async def execute(
        self,
        claim: WorkerClaim,
        request_payload: bytes,
        *,
        deadline: float,
        stop: asyncio.Event,
    ) -> WorkerExecutionOutcome:
        self.called += 1
        if self.stop_during_run is not None:
            self.stop_during_run.set()
            return WorkerExecutionOutcome(error_class="timeout", closure=None)

        async def noop() -> None:
            return None

        turn = await self.team_case.runner.run(
            request_payload,
            claim.current_grant,
            claim.grant_history,
            deadline=deadline,
            stop=stop,
            authorize=noop,
        )
        assert isinstance(turn, TeamTurn)
        prepared = prepare_agent_artifacts(
            turn.session,
            model=turn.model,
            price=claim.price_table,
            worker_id=claim.current_grant.worker_id,
            attempt_id=claim.attempt_id,
            node_path=claim.node_path,
            duration_ms=10,
            request_digest="sha256:" + sha256(request_payload).hexdigest(),
        )
        assert isinstance(prepared, PersonalResult)
        return WorkerExecutionOutcome(
            result=WorkerAgentResultPayload(
                summary=OpaqueObject(prepared.summary),
                session=OpaqueObject(prepared.session),
                model=prepared.model,
                source_binding_digest=prepared.source_binding_digest,
            ),
            usage=turn.session.usage,
            usage_coverage=turn.session.usage_coverage,
            closure=turn.closure,
        )


@asynccontextmanager
async def running_tls_server(
    app: ASGIApp,
    tls_context: ssl.SSLContext,
    port: int,
    diagnostics: ProcessDiagnostics,
) -> AsyncGenerator[str]:
    server = ApiServer(
        app,
        port,
        diagnostics.logger("api"),
        tls_context=tls_context,
        host="127.0.0.1",
    )
    task = asyncio.create_task(server.serve())
    deadline = asyncio.get_running_loop().time() + 5.0
    try:
        while not server.started or server.bound_port is None:
            if task.done():
                raise RuntimeError("TLS test server exited before starting.")
            if asyncio.get_running_loop().time() >= deadline:
                raise RuntimeError("TLS test server failed to start in time.")
            await asyncio.sleep(0.01)
        yield f"https://127.0.0.1:{server.bound_port}"
    finally:
        server.should_exit = True
        await task
        await server.drain()


@pytest.mark.asyncio
async def test_worker_tls_fixture_settles_cancelled_startup(
    api_capture: Capture,
) -> None:
    starting = asyncio.Event()
    resume = asyncio.Event()
    closed = asyncio.Event()

    @asynccontextmanager
    async def startup(app: FastAPI) -> AsyncGenerator[None]:
        starting.set()
        await resume.wait()
        try:
            yield
        finally:
            closed.set()

    async def open_worker() -> None:
        app = FastAPI(lifespan=startup)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        async with running_tls_server(app, context, 0, api_capture.diagnostics):
            raise AssertionError("Cancelled startup exposed a worker address.")

    async with asyncio.timeout(5):
        task = asyncio.create_task(open_worker())
        await starting.wait()

        task.cancel()
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert closed.is_set()


def test_storage_settings_validation(tmp_path: Path) -> None:
    staging = str(tmp_path / "staging")
    store_id = "a" * 64

    local = read_team_storage_settings({STORAGE_DIR_ENV: staging})
    s3_https = read_team_storage_settings(
        {
            STORAGE_DIR_ENV: staging,
            S3_BUCKET_ENV: "kora-artifacts",
            S3_ENDPOINT_ENV: "https://objects.example.internal",
            S3_ACCESS_KEY_ENV: "access-value",
            S3_SIGNING_KEY_ENV: "secret-value",
            S3_STORE_ID_ENV: store_id,
        }
    )
    s3_http = read_team_storage_settings(
        {
            STORAGE_DIR_ENV: staging,
            S3_BUCKET_ENV: "kora-artifacts",
            S3_ENDPOINT_ENV: "http://127.0.0.1:9000",
            S3_ACCESS_KEY_ENV: "access-value",
            S3_SIGNING_KEY_ENV: "secret-value",
            S3_STORE_ID_ENV: store_id,
            S3_ALLOW_HTTP_ENV: "1",
        }
    )

    assert local.s3 is None
    assert s3_https.s3 is not None
    assert s3_https.s3.allow_http is False
    assert "secret-value" not in repr(s3_https)
    assert s3_http.s3 is not None
    assert s3_http.s3.allow_http is True
    with pytest.raises(TeamStorageConfigError, match="missing_storage_dir"):
        read_team_storage_settings({})
    with pytest.raises(TeamStorageConfigError, match="invalid_storage_dir"):
        read_team_storage_settings({STORAGE_DIR_ENV: "relative/path"})
    with pytest.raises(TeamStorageConfigError, match="incomplete_s3_configuration"):
        read_team_storage_settings(
            {STORAGE_DIR_ENV: staging, S3_BUCKET_ENV: "kora-artifacts"}
        )
    with pytest.raises(TeamStorageConfigError, match="invalid_s3_endpoint"):
        read_team_storage_settings(
            {
                STORAGE_DIR_ENV: staging,
                S3_BUCKET_ENV: "kora-artifacts",
                S3_ENDPOINT_ENV: "http://127.0.0.1:9000",
                S3_ACCESS_KEY_ENV: "access-value",
                S3_SIGNING_KEY_ENV: "secret-value",
                S3_STORE_ID_ENV: store_id,
            }
        )
    with pytest.raises(TeamStorageConfigError, match="invalid_s3_store_id"):
        read_team_storage_settings(
            {
                STORAGE_DIR_ENV: staging,
                S3_BUCKET_ENV: "kora-artifacts",
                S3_ENDPOINT_ENV: "https://objects.example.internal",
                S3_ACCESS_KEY_ENV: "access-value",
                S3_SIGNING_KEY_ENV: "secret-value",
                S3_STORE_ID_ENV: "bad",
            }
        )


def test_serve_team_refuses_invalid_tls_origin_admin_and_partial_worker(
    tmp_path: Path,
) -> None:
    tls = write_tls_material(tmp_path)
    env = _base_server_env(tmp_path, tls, 8443)
    allowlist = json.dumps([{"issuer": ISSUER, "subject": SUBJECT}])

    parsed = read_team_server_settings({**env, INSTANCE_ADMIN_ENV: allowlist})
    context = build_team_tls_context(parsed)

    assert parsed.instance_admins == frozenset({(ISSUER, SUBJECT)})
    assert not parsed.store_patches
    assert not read_team_server_settings(
        {**env, TEAM_STORE_PATCHES_ENV: "0"}
    ).store_patches
    assert read_team_server_settings({**env, TEAM_STORE_PATCHES_ENV: "1"}).store_patches
    for value in ("", "true", " 1", "01"):
        with pytest.raises(TeamServerConfigError, match="invalid_patch_storage"):
            read_team_server_settings({**env, TEAM_STORE_PATCHES_ENV: value})
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2
    with pytest.raises(TeamServerConfigError, match="invalid_origin"):
        read_team_server_settings({**env, TEAM_ORIGIN_ENV: "http://127.0.0.1:8443"})
    with pytest.raises(TeamServerConfigError, match="missing_tls_configuration"):
        read_team_server_settings(
            {k: v for k, v in env.items() if k != TEAM_TLS_KEY_ENV}
        )
    bad_key = read_team_server_settings(
        {**env, TEAM_TLS_KEY_ENV: str(tls.encrypted_key_file)}
    )
    with pytest.raises(TeamServerConfigError, match="encrypted_tls_key"):
        build_team_tls_context(bad_key)
    with pytest.raises(TeamServerConfigError, match="invalid_instance_admin"):
        read_team_server_settings({**env, INSTANCE_ADMIN_ENV: "not-json"})
    with pytest.raises(TeamServerConfigError, match="incomplete_worker_binding"):
        read_team_server_settings({**env, TEAM_WORKER_ID_ENV: "worker-1"})
    with pytest.raises(TeamServerConfigError, match="incomplete_worker_binding"):
        read_team_server_settings(
            {**env, TEAM_WORKER_HARNESS_ENV: "pi", TEAM_WORKER_ID_ENV: "worker-1"}
        )
    with pytest.raises(TeamServerConfigError, match="unsupported_worker_harness"):
        read_team_server_settings({**env, TEAM_WORKER_HARNESS_ENV: "unknown"})
    with pytest.raises(TeamServerConfigError, match="invalid_host"):
        read_team_server_settings(env, host="::1")
    with pytest.raises(TeamServerConfigError, match="invalid_host"):
        read_team_server_settings(env, host="localhost")


def _sqlite_settings(path: Path) -> DatabaseSettings:
    return read_database_settings({"KORA_DATABASE_URL": f"sqlite+aiosqlite:///{path}"})


@pytest.mark.asyncio
async def test_restart_reclaims_due_patch_even_when_storage_is_off(
    tmp_path: Path, api_capture: Capture
) -> None:
    env = _base_server_env(tmp_path, write_tls_material(tmp_path), 8443)
    settings = read_team_server_settings(env)
    await upgrade_database(settings.database)
    db = Database(settings.database)
    clock = AuthorityClock(START + datetime.timedelta(days=1))
    try:
        async with db.transaction() as connection:
            seed = Seeder(connection)
            ns, run_id, node = await seed_patch_scope(seed)
            identity = await seed.attempt(node, "succeeded")
            await save_bytes(connection, identity, b"deleted on restart")
            await connection.execute(
                update(run)
                .where(run.c.id == run_id)
                .values(
                    status="succeeded",
                    finished_at=START,
                    retention_version=1,
                    retention={"transcripts": "1d", "artifact_payloads": "forever"},
                )
            )
            (before,) = await read_patches(connection, ns, run_id)

        with isolated_owner() as owner:
            deployment = DeploymentPreparer(
                clock,
                owner,
                parameter_binding=parameter_binding(),
                binding=publication_binding(),
            )
            async with open_team_server(
                settings, clock, api_capture.diagnostics, deployment
            ):
                async with db.read_snapshot() as reader:
                    (after,) = await read_patches(reader, ns, run_id)

        assert not settings.store_patches
        assert before.stored
        assert before.present
        assert after == replace(before, present=False)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_verify_team_database_refuses_unprepared_and_unbootstrapped(
    tmp_path: Path,
) -> None:
    root = tmp_path / "verify"
    root.mkdir(parents=True, exist_ok=True)
    missing_db = Database(_sqlite_settings(root / "missing.sqlite"))
    unmigrated_path = root / "empty.sqlite"
    with closing(sqlite3.connect(unmigrated_path)) as connection, connection:
        connection.execute("CREATE TABLE placeholder (id INTEGER PRIMARY KEY)")
    unmigrated_db = Database(_sqlite_settings(unmigrated_path))
    migrated_settings = _sqlite_settings(root / "migrated.sqlite")
    await upgrade_database(migrated_settings)
    migrated_db = Database(migrated_settings)
    bootstrapped_settings = _sqlite_settings(root / "bootstrapped.sqlite")
    await upgrade_database(bootstrapped_settings)
    bootstrapped_db = Database(bootstrapped_settings)
    clock = AuthorityClock()

    try:
        await bootstrap_team(bootstrapped_db, "default", ISSUER, SUBJECT, clock.now)
        namespace_id = await verify_team_database(bootstrapped_db, "default")

        assert len(namespace_id) > 0
        with pytest.raises(TeamServerConfigError, match="database_unprepared"):
            await verify_team_database(missing_db, "default")
        with pytest.raises(TeamServerConfigError, match="database_migrations_pending"):
            await verify_team_database(unmigrated_db, "default")
        with pytest.raises(TeamServerConfigError, match="namespace_not_bootstrapped"):
            await verify_team_database(migrated_db, "default")
    finally:
        await missing_db.close()
        await unmigrated_db.close()
        await migrated_db.close()
        await bootstrapped_db.close()


def test_worker_settings_enforce_https_and_reject_db_or_s3_credentials(
    tmp_path: Path,
) -> None:
    tls = write_tls_material(tmp_path)
    base_env = {
        "KORA_URL": "https://127.0.0.1:8443",
        WORKER_AUTH_VARIABLE: BEARER,
        "KORA_WORKER_ID": "worker-1",
        "KORA_WORKER_EXECUTION_DOMAIN_ID": "01J00000000000000000000001",
        "KORA_CA_BUNDLE": str(tls.ca_bundle),
    }

    settings = read_http_worker_settings(base_env)

    assert settings.origin == "https://127.0.0.1:8443"
    assert settings.ca_bundle == tls.ca_bundle
    assert BEARER not in repr(settings)
    with pytest.raises(HttpWorkerConfigError, match="https_required"):
        read_http_worker_settings({**base_env, "KORA_URL": "http://127.0.0.1:8443"})
    with pytest.raises(HttpWorkerConfigError, match="missing_worker_token"):
        read_http_worker_settings(
            {k: v for k, v in base_env.items() if k != WORKER_AUTH_VARIABLE}
        )
    for forbidden_key in sorted(FORBIDDEN_WORKER_ENV):
        with pytest.raises(HttpWorkerConfigError, match="forbidden_worker_credentials"):
            read_http_worker_settings({**base_env, forbidden_key: "secret-value"})


@pytest.mark.asyncio
async def test_mounted_worker_agent_routes_return_canonical_404_405_and_401(
    case: TeamCase,
) -> None:
    async with case.open() as (worker, _):
        execution = AgentExecution(
            case.service.database,
            case.service.clock,
            case.service.identifiers,
            case.service.profile.limits,
            case.service.records,
            team=worker.execution,
        )
        route = WorkerAgentHttpRoute(
            database=case.service.database,
            authenticator=StaticTokenAuthenticator({}, case.service.database),
            execution=execution,
            store=case.service.records.storage,
            prepare_request=lambda claim: (
                prepare_team_request(
                    claim,
                    worker.installation,
                    version=worker.channel.version,
                    harness=worker.channel.harness,
                ).payload
            ),
            runtimes={"local": case.service.capabilities},
            limits=case.service.profile.limits,
            clock=case.service.clock,
            diagnostics=case.service.diagnostics,
        )
        app = create_application(
            StaticTokenAuthenticator({}, case.service.database),
            case.service.diagnostics,
            case.service.clock,
            case.service.identifiers.new,
            worker_agent=route,
        )
        auth_headers = {"Authorization": f"Bearer {case.credential.token}"}
        async with (
            lifespan(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=ORIGIN,
                trust_env=False,
            ) as http_client,
        ):
            unknown = await http_client.post(
                "/api/v1/worker-agent/unknown", headers=auth_headers
            )
            wrong_method = await http_client.get(
                WORKER_AGENT_SEAL_PATH.format(attempt_id="01J00000000000000000000001"),
                headers=auth_headers,
            )
            unauthenticated = await http_client.post(
                WORKER_AGENT_COMPLETE_PATH.format(
                    attempt_id="01J00000000000000000000001"
                ),
                json={},
            )
            caller_bearer = secrets.token_urlsafe(16)
            async with case.service.database.transaction() as writer:
                from sqlalchemy import insert

                await writer.execute(
                    insert(api_token).values(
                        id=case.service.identifiers.new(),
                        kind="user",
                        digest=sha256(caller_bearer.encode()).hexdigest(),
                        owner="user-1",
                        namespaces=[
                            {
                                "namespace_id": case.service.namespace_id,
                                "transcripts": True,
                            }
                        ],
                        approve=False,
                        platform=False,
                        runtime=None,
                        expires_at=None,
                        created_at=case.service.clock.now(),
                        updated_at=case.service.clock.now(),
                    )
                )
            forbidden = await http_client.post(
                WORKER_AGENT_SEAL_PATH.format(attempt_id="01J00000000000000000000001"),
                headers={"Authorization": f"Bearer {caller_bearer}"},
                json={},
            )

        assert unknown.status_code == 404
        assert "detail" not in unknown.json()
        assert unknown.json()["error"]["code"] == "API001"
        assert wrong_method.status_code == 405
        assert wrong_method.headers["allow"] == "POST"
        assert wrong_method.headers["cache-control"] == "no-store"
        assert "detail" not in wrong_method.json()
        assert wrong_method.json()["error"]["code"] == "API012"
        assert unauthenticated.status_code == 401
        assert unauthenticated.headers["cache-control"] == "no-store"
        assert unauthenticated.json()["error"]["code"] == "API009"
        assert forbidden.status_code == 403
        assert forbidden.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_team_worker_authority_current_tracks_revocation(
    tmp_path: Path,
) -> None:
    root = tmp_path / "auth"
    root.mkdir(parents=True, exist_ok=True)
    settings = _sqlite_settings(root / "team.sqlite")
    await upgrade_database(settings)
    database = Database(settings)
    clock = AuthorityClock()
    ids = IdentifierGenerator(clock.now)
    incarnation = ids.new()
    domain = ids.new()

    try:
        await bootstrap_team(database, "default", ISSUER, SUBJECT, clock.now)
        issued = await issue_worker_token(
            database, "worker-a", "default", "local", clock.now
        )
        async with database.read_snapshot() as reader:
            ns_id = await reader.scalar(
                namespace.select().with_only_columns(namespace.c.id)
            )
            assert type(ns_id) is str
            active = await team_worker_authority_current(
                reader,
                Dialect.SQLITE,
                "worker-a",
                ns_id,
                "local",
                incarnation,
                domain,
                clock.now(),
                lock=False,
            )
        async with database.transaction() as writer:
            await writer.execute(
                update(api_token)
                .where(api_token.c.id == issued.token_id)
                .values(expires_at=clock.now() - datetime.timedelta(seconds=1))
            )
        async with database.read_snapshot() as reader:
            revoked = await team_worker_authority_current(
                reader,
                Dialect.SQLITE,
                "worker-a",
                ns_id,
                "local",
                incarnation,
                domain,
                clock.now(),
                lock=False,
            )

        assert active is True
        assert revoked is False
    finally:
        await database.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "timing",
    [
        "normal",
        "busy_writer",
        "busy_twice",
        "before_launch",
        "before_seal",
        "after_seal",
        "after_heartbeat",
        "no_registry",
        "no_registry_before_seal",
    ],
)
@pytest.mark.parametrize("team_harness", ["codex", "pi"])
async def test_https_worker_round_trip_and_graceful_cancel_without_closure(
    timing: str,
    case: TeamCase,
    tmp_path: Path,
    preparer: DeploymentPreparer,
) -> None:
    tls = write_tls_material(tmp_path)
    env = {
        "KORA_DATABASE_URL": str(case.service.database.settings.url),
        STORAGE_DIR_ENV: str(tmp_path / "server-storage"),
        TEAM_ORIGIN_ENV: ORIGIN,
        TEAM_TLS_CERT_ENV: str(tls.cert_file),
        TEAM_TLS_KEY_ENV: str(tls.key_file),
        TEAM_WORKER_HARNESS_ENV: case.service.harness,
        TEAM_WORKER_ID_ENV: case.credential.principal.owner,
        TEAM_WORKER_INCARNATION_ENV: case.service.identifiers.new(),
        TEAM_WORKER_DOMAIN_ENV: case.service.identifiers.new(),
    }
    server_settings = read_team_server_settings(env, host="127.0.0.1", port=0)
    with pytest.raises(TeamServerConfigError, match="unsupported_worker_harness"):
        read_team_server_settings(
            {**env, TEAM_WORKER_HARNESS_ENV: "unknown"}, host="127.0.0.1", port=0
        )
    assert server_settings.worker_binding is not None
    assert server_settings.worker_binding.harness == case.service.harness
    binding: TeamWorkerBindingSettings = server_settings.worker_binding

    async with case.open() as (embedded_worker, browser):
        operator = await case.login(browser, SUBJECT)
        viewer = await case.login(browser, "colleague")
        _, version = await case.publish(browser, operator)
        run_id = await case.start(browser, operator, version)
        claim_response = await embedded_worker.next_claim()
        grant = claim_response.current_grant
        bound_settings = replace(
            server_settings,
            worker_binding=replace(
                binding,
                worker_id=grant.worker_id,
                incarnation_id=grant.incarnation_id,
                execution_domain_id=grant.execution_domain_id,
            ),
        )
        apps = build_team_server_apps(
            bound_settings,
            case.service.database,
            case.service.namespace_id,
            case.service.records.storage,
            case.service.clock,
            case.service.diagnostics,
            preparer,
            prepare_request=lambda claim: (
                prepare_team_request(
                    claim,
                    embedded_worker.installation,
                    version=embedded_worker.channel.version,
                    harness=embedded_worker.channel.harness,
                ).payload
            ),
        )
        assert apps.controller is not None
        apps.controller.activate()
        tls_context = build_team_tls_context(bound_settings)
        worker_env = {WORKER_AUTH_VARIABLE: case.credential.token}
        no_registry = timing in ("no_registry", "no_registry_before_seal")
        executor = _FixtureExecutor(
            case, registry=None if no_registry else tmp_path / "registry"
        )
        path = f"/api/v1/namespaces/default/runs/{run_id}/cancel"
        receipts: list[str] = []

        async def cancel() -> None:
            page = await browser.get(path + "-preview", headers=operator)
            response = await browser.post(
                path, headers=operator, json={"revision": page.json()["revision"]}
            )
            receipts.append(response.json()["status"])

        database = case.service.database
        repeated = timing == "busy_twice"
        busy = repeated or timing == "busy_writer"
        usage: list[UsageReport] = []
        closures: list[WorkerHeartbeat] = []

        class Control(KoraClient):
            heartbeats = 0

            async def report_usage(
                self, attempt_id: str, report: UsageReport
            ) -> AcceptedUsageReport:
                usage.append(report)
                if busy and len(usage) == 1 and database.dialect is Dialect.POSTGRESQL:
                    async with database.transaction() as writer:
                        await TransitionLocks(writer).acquire_run(claim_response.run_id)
                        return await super().report_usage(attempt_id, report)
                return await super().report_usage(attempt_id, report)

            async def heartbeat_attempt(
                self, attempt_id: str, heartbeat: WorkerHeartbeat
            ) -> HeartbeatResponse:
                self.heartbeats += 1
                if heartbeat.evidence is not None:
                    closures.append(heartbeat)
                    if repeated or (
                        busy
                        and len(closures) == 1
                        and database.dialect is Dialect.SQLITE
                    ):
                        async with database.transaction() as writer:
                            await TransitionLocks(writer).acquire_run(
                                claim_response.run_id
                            )
                            return await super().heartbeat_attempt(
                                attempt_id, heartbeat
                            )
                if timing == "after_seal" and self.heartbeats == 2:
                    await cancel()
                response = await super().heartbeat_attempt(attempt_id, heartbeat)
                if not receipts and (
                    timing in ("before_seal", "no_registry_before_seal")
                    and self.heartbeats == 1
                    or timing == "after_heartbeat"
                    and heartbeat.evidence is not None
                ):
                    await cancel()
                return response

        async with (
            running_tls_server(
                apps.primary,
                tls_context,
                server_settings.port,
                case.service.diagnostics,
            ) as origin,
            TeamHttpWorkerClient.from_environment(
                origin, worker_env, ca_bundle=tls.ca_bundle
            ) as worker_http,
            Control(
                origin,
                case.credential.token,
                ca_bundle=tls.ca_bundle,
                diagnostics=case.service.diagnostics,
            ) as control,
        ):
            process = grant.process
            assert isinstance(process, ProcessIdentity)
            loop = TeamHttpWorkerLoop(
                worker_id=grant.worker_id,
                incarnation_id=grant.incarnation_id,
                execution_domain_id=grant.execution_domain_id,
                runtime="local",
                version=embedded_worker.registration.version,
                process=process,
                control=control,
                worker_http=worker_http,
                executor=executor,
                prepare_request=lambda claim: (
                    prepare_team_request(
                        claim,
                        embedded_worker.installation,
                        version=embedded_worker.channel.version,
                        harness=embedded_worker.channel.harness,
                    ).payload
                ),
                clock=case.service.clock,
                identifiers=case.service.identifiers,
            )
            if timing in ("before_launch", "no_registry"):
                await cancel()
            if repeated:
                with pytest.raises(ApiError) as refusal:
                    await loop.execute_claim(claim_response)
                assert refusal.value.status == 409
                assert refusal.value.code == "API002"
                first = None
            else:
                first = await loop.execute_claim(claim_response)
            completed = first
            current = await browser.get(path + "-preview", headers=operator)
            if timing in (
                "before_launch",
                "before_seal",
                "after_seal",
                "after_heartbeat",
            ):
                run_id = await case.start(browser, operator, version, key="next")
                async with asyncio.timeout(30):
                    following = await loop.claim()
                    while following is None:
                        following = await loop.claim()
                    claim_response = following
                    completed = await loop.execute_claim(following)

            result_response = await browser.get(
                f"/api/v1/namespaces/default/runs/{run_id}/result",
                headers=viewer,
            )

        assert not loop.stop.is_set()
        if busy:
            if database.dialect is Dialect.POSTGRESQL:
                assert len(usage) == 2
                assert usage[0] == usage[1]
                assert len(closures) == 1
            else:
                assert len(closures) == 2
                assert closures[0] == closures[1]
                assert len(usage) == 1
            if repeated:
                assert executor.called == 1
                assert current.json()["outstanding_attempts"] == 1
                assert result_response.status_code == 409
                apps.controller.drain()
                assert apps.controller.confirmed() is False
                return
        elif timing != "normal":
            assert first is None
            assert receipts == [
                "cancelled" if timing == "after_heartbeat" else "cancellation_requested"
            ]
            assert current.json()["run_status"] == "cancelled"
            assert current.json()["outstanding_attempts"] == int(no_registry)
        if no_registry:
            assert executor.called == 0
            assert result_response.status_code == 409
            assert (
                result_response.json()["error"]["details"]["reason"] == "run_cancelled"
            )
            apps.controller.drain()
            assert apps.controller.confirmed() is False
            return
        assert completed is not None
        assert completed.accepted == "complete"
        assert completed.attempt_id == claim_response.attempt_id
        assert completed.outcome == "succeeded"
        assert executor.called == (2 if timing == "after_heartbeat" else 1)
        assert result_response.status_code == 200
        saved = RunResult.model_validate_json(result_response.content)
        assert saved.output == ANSWER
        assert saved.run_id == run_id
        assert len(saved.usage) == 1
        assert saved.usage[0].output_tokens == 10
        apps.controller.drain()
        assert apps.controller.confirmed() is False


@pytest.mark.asyncio
async def test_graceful_shutdown_never_fabricates_closure_or_calls_complete(
    case: TeamCase,
    tmp_path: Path,
    preparer: DeploymentPreparer,
) -> None:
    tls = write_tls_material(tmp_path)
    async with case.open() as (embedded_worker, browser):
        operator = await case.login(browser, SUBJECT)
        _, version = await case.publish(browser, operator)
        await case.start(browser, operator, version)
        claim_response = await embedded_worker.next_claim()
        grant = claim_response.current_grant
        env = {
            "KORA_DATABASE_URL": str(case.service.database.settings.url),
            STORAGE_DIR_ENV: str(tmp_path / "server-storage"),
            TEAM_ORIGIN_ENV: ORIGIN,
            TEAM_TLS_CERT_ENV: str(tls.cert_file),
            TEAM_TLS_KEY_ENV: str(tls.key_file),
            TEAM_WORKER_ID_ENV: grant.worker_id,
            TEAM_WORKER_INCARNATION_ENV: grant.incarnation_id,
            TEAM_WORKER_DOMAIN_ENV: grant.execution_domain_id,
        }
        server_settings = read_team_server_settings(env, host="127.0.0.1", port=0)
        apps = build_team_server_apps(
            server_settings,
            case.service.database,
            case.service.namespace_id,
            case.service.records.storage,
            case.service.clock,
            case.service.diagnostics,
            preparer,
            prepare_request=lambda claim: (
                prepare_team_request(
                    claim,
                    embedded_worker.installation,
                    version=embedded_worker.channel.version,
                    harness=embedded_worker.channel.harness,
                ).payload
            ),
        )
        assert apps.controller is not None
        apps.controller.activate()
        tls_context = build_team_tls_context(server_settings)
        worker_env = {WORKER_AUTH_VARIABLE: case.credential.token}
        stop = asyncio.Event()
        executor = _FixtureExecutor(case, stop_during_run=stop)

        async with (
            running_tls_server(
                apps.primary,
                tls_context,
                server_settings.port,
                case.service.diagnostics,
            ) as origin,
            TeamHttpWorkerClient.from_environment(
                origin, worker_env, ca_bundle=tls.ca_bundle
            ) as worker_http,
            KoraClient(
                origin,
                case.credential.token,
                ca_bundle=tls.ca_bundle,
                diagnostics=case.service.diagnostics,
            ) as control,
        ):
            process = grant.process
            assert isinstance(process, ProcessIdentity)
            loop = TeamHttpWorkerLoop(
                worker_id=grant.worker_id,
                incarnation_id=grant.incarnation_id,
                execution_domain_id=grant.execution_domain_id,
                runtime="local",
                version=embedded_worker.registration.version,
                process=process,
                control=control,
                worker_http=worker_http,
                executor=executor,
                prepare_request=lambda claim: (
                    prepare_team_request(
                        claim,
                        embedded_worker.installation,
                        version=embedded_worker.channel.version,
                        harness=embedded_worker.channel.harness,
                    ).payload
                ),
                clock=case.service.clock,
                identifiers=case.service.identifiers,
                stop=stop,
            )
            outcome = await loop.execute_claim(claim_response)

        assert outcome is None
        assert stop.is_set() is True
        assert executor.called == 1


def test_open_team_server_refuses_bad_tls_without_leaking_paths(
    tmp_path: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    tls = write_tls_material(tmp_path)
    env = _base_server_env(tmp_path, tls, 8443)
    settings = read_team_server_settings(
        {**env, TEAM_TLS_KEY_ENV: str(tls.encrypted_key_file)}
    )

    async def attempt() -> None:
        async with open_team_server(
            settings, AuthorityClock(), api_capture.diagnostics, preparer
        ):
            pass

    with pytest.raises(TeamServerConfigError, match="encrypted_tls_key") as raised:
        asyncio.run(attempt())
    records = api_capture.finish()

    assert str(tmp_path) not in str(raised.value)
    assert str(tls.encrypted_key_file) not in str(raised.value)
    assert str(tmp_path) not in json.dumps(records)
    assert str(tls.encrypted_key_file) not in json.dumps(records)


def test_cli_serve_team_and_worker_help_and_refusals(api_capture: Capture) -> None:
    runner = CliRunner()
    app = compose_application({}, api_capture.diagnostics)

    errors: list[str] = []
    forbidden_errors: list[str] = []
    credentials = {
        WORKER_AUTH_VARIABLE: BEARER,
        "KORA_WORKER_ID": "worker-1",
        "KORA_WORKER_EXECUTION_DOMAIN_ID": "01J00000000000000000000001",
    }
    forbidden = {
        **credentials,
        "KORA_URL": "https://127.0.0.1:8443",
        S3_SIGNING_KEY_ENV: "top-secret-s3-value",
    }
    original = forbidden.copy()

    serve_help = runner.invoke(app, ["serve-team", "--help"])
    worker_help = runner.invoke(app, ["worker", "--help"])
    worker_exit = run_worker_command(
        {**credentials, "KORA_URL": "http://127.0.0.1:8443"},
        api_capture.diagnostics,
        errors.append,
    )
    forbidden_exit = run_worker_command(
        forbidden, api_capture.diagnostics, forbidden_errors.append
    )
    records = api_capture.finish()

    assert serve_help.exit_code == 0
    assert "--worker-port" in serve_help.output
    assert "--namespace" in serve_help.output
    assert worker_help.exit_code == 0
    assert "--worker-id" in worker_help.output
    assert "--claude" in worker_help.output
    assert "--once" in worker_help.output
    assert "code 78" in " ".join(worker_help.output.split())
    assert worker_exit == WORKER_EXIT_CONFIG
    assert errors == ["kora: worker startup refused (https_required)\n"]
    assert forbidden_exit == WORKER_EXIT_CONFIG
    assert forbidden_errors == [
        "kora: worker startup refused (forbidden_worker_credentials)\n"
    ]
    assert forbidden == original
    assert [
        record["reason"]
        for record in records
        if record["event"] == "team_worker_http.refused"
    ] == ["https_required", "forbidden_worker_credentials"]
    output = "".join(errors + forbidden_errors) + json.dumps(records)
    assert "top-secret-s3-value" not in output
    assert BEARER not in output


def test_worker_runtime_unavailable_and_secret_admission_refusals(
    tmp_path: Path,
    api_capture: Capture,
) -> None:
    tls = write_tls_material(tmp_path)
    base_env = {
        "KORA_URL": "https://127.0.0.1:8443",
        WORKER_AUTH_VARIABLE: BEARER,
        "KORA_WORKER_ID": "worker-1",
        "KORA_WORKER_EXECUTION_DOMAIN_ID": "domain-alpha",
        "KORA_CA_BUNDLE": str(tls.ca_bundle),
    }
    valid_errors: list[str] = []
    short_errors: list[str] = []
    invalid_errors: list[str] = []
    s3_settings = read_team_storage_settings(
        {
            STORAGE_DIR_ENV: str(tmp_path / "staging"),
            S3_BUCKET_ENV: "kora-artifacts",
            S3_ENDPOINT_ENV: "https://objects.example.internal",
            S3_ACCESS_KEY_ENV: "short",
            S3_SIGNING_KEY_ENV: "also-short",
            S3_STORE_ID_ENV: "b" * 64,
        }
    )

    valid_exit = run_worker_command(
        base_env, api_capture.diagnostics, valid_errors.append
    )
    short_exit = run_worker_command(
        {**base_env, WORKER_AUTH_VARIABLE: "abc1234"},
        api_capture.diagnostics,
        short_errors.append,
    )
    invalid_exit = run_worker_command(
        {**base_env, WORKER_AUTH_VARIABLE: "bad token with spaces"},
        api_capture.diagnostics,
        invalid_errors.append,
    )

    assert valid_exit == WORKER_EXIT_CONFIG
    assert valid_errors == [
        "kora: worker startup refused (worker_runtime_unavailable)\n"
    ]
    assert short_exit == WORKER_EXIT_CONFIG
    assert short_errors == ["kora: worker startup refused (invalid_worker_token)\n"]
    assert "abc1234" not in "".join(short_errors)
    assert invalid_exit == WORKER_EXIT_CONFIG
    assert invalid_errors == ["kora: worker startup refused (invalid_worker_token)\n"]
    from contextlib import ExitStack

    with ExitStack() as resources:
        with pytest.raises(TeamStorageConfigError, match="invalid_s3_credentials"):
            open_team_artifacts(
                s3_settings,
                "01J00000000000000000000001",
                api_capture.diagnostics,
                resources,
            )


def test_worker_agent_route_requires_matching_deployment_team_execution(
    tmp_path: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    sqlite_path = tmp_path / "mismatch.sqlite"
    settings = _sqlite_settings(sqlite_path)
    asyncio.run(upgrade_database(settings))
    database = Database(settings)
    clock = AuthorityClock()
    ids = IdentifierGenerator(clock.now)
    from kora.api.installed_worker import installed_worker_profile
    from kora.engine.team_execution import TeamExecution
    from kora.plugins.runtime.local.configuration import LocalRuntimeConfiguration
    from kora.standalone.agent_artifacts import AgentArtifacts
    from kora.standalone.agent_records import AgentRecords

    profile = installed_worker_profile("2000", heartbeat=True)
    assert profile is not None
    capabilities = LocalRuntimeConfiguration(state_root=None).capabilities()
    selection = replace(deployment_selection("codex", capabilities), team_agent=True)
    deployment_without_team = GraphServices(
        database, preparer, selection, ids, team_execution=None
    )
    records = AgentRecords(
        database, AgentArtifacts(tmp_path / "artifacts"), clock, ids, "ns-1"
    )
    execution = TeamExecution(
        "codex",
        "local",
        "worker-1",
        "inc-1",
        "domain-1",
        lambda: True,
        "ns-1",
    )
    agent_exec = AgentExecution(
        database, clock, ids, profile.limits, records, team=execution
    )
    route = WorkerAgentHttpRoute(
        database=database,
        authenticator=StaticTokenAuthenticator({}, database),
        execution=agent_exec,
        store=records.storage,
        prepare_request=lambda _claim: b"{}",
        runtimes={"local": capabilities},
        limits=profile.limits,
        clock=clock,
        diagnostics=api_capture.diagnostics,
    )

    with pytest.raises(ValueError, match="share the deployment team execution"):
        create_application(
            StaticTokenAuthenticator({}, database),
            api_capture.diagnostics,
            clock,
            ids.new,
            deployment_without_team,
            worker_agent=route,
        )
    asyncio.run(database.close())


def artifact_routes(app: ApiExchange) -> set[tuple[str, str, bool]]:
    framework = app.application
    assert isinstance(framework, FastAPI)
    return {
        (method, route.path, route.include_in_schema)
        for route in framework.routes
        if isinstance(route, APIRoute) and "/artifacts" in route.path
        for method in route.methods or ()
    }


@pytest.mark.asyncio
async def test_serve_team_artifacts_only_mount_on_oidc_primary(
    database: Database,
    api_capture: Capture,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with database.transaction() as writer:
        namespace_id = await Seeder(writer).namespace()
    clock = AuthorityClock()
    env = _base_server_env(tmp_path, write_tls_material(tmp_path), 8480)
    settings = read_team_server_settings(env, port=8480, worker_port=8481)
    artifacts = AgentArtifacts(tmp_path / "artifacts")
    async with httpx.AsyncClient(trust_env=False) as transport:
        team = team_routes(
            settings.origin,
            ConsoleAssets(b"<html><head></head></html>", {}),
            database,
            clock,
            replace(
                client, redirect_uri=settings.origin + RouteName.OIDC_CALLBACK.value
            ),
            transport,
        )

        split = build_team_server_apps(
            settings,
            database,
            namespace_id,
            artifacts,
            clock,
            api_capture.diagnostics,
            preparer,
            team=team,
        )
        workers = build_team_server_apps(
            replace(settings, worker_port=None),
            database,
            namespace_id,
            artifacts,
            clock,
            api_capture.diagnostics,
            preparer,
        )

    assert artifact_routes(split.primary) == {
        ("GET", prefix + path, prefix == "")
        for prefix in ("", "/console")
        for path in (
            "/api/v1/namespaces/{ns}/runs/{run}/artifacts",
            "/api/v1/namespaces/{ns}/artifacts/{art}",
            "/api/v1/namespaces/{ns}/artifacts/{art}/lineage",
        )
    }
    assert split.worker is not None
    assert not artifact_routes(split.worker)
    assert workers.worker is None
    assert not artifact_routes(workers.primary)


@pytest.mark.asyncio
async def test_serve_team_worker_port_bind_failure_returns_exit_70(
    tmp_path: Path,
    api_capture: Capture,
    client: object,
) -> None:
    from kora.__main__ import serving_deployment_preparer

    assert isinstance(client, OidcClient)
    oidc_client = client
    tls = write_tls_material(tmp_path)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        occupied_port = int(blocker.getsockname()[1])
        env = _base_server_env(tmp_path, tls, 8480)
        settings = read_team_server_settings(
            env, host="127.0.0.1", port=0, worker_port=occupied_port
        )
        await upgrade_database(settings.database)
        db = Database(settings.database)
        clock = AuthorityClock()
        try:
            await bootstrap_team(db, "default", ISSUER, SUBJECT, clock.now)
        finally:
            await db.close()
        signals = ServingSignals()

        def make_team(database: Database, transport: httpx.AsyncClient) -> TeamRoutes:
            return team_routes(
                settings.origin,
                ConsoleAssets(b"doc", {}),
                database,
                clock,
                replace(
                    oidc_client,
                    redirect_uri=settings.origin + RouteName.OIDC_CALLBACK.value,
                ),
                transport,
            )

        async with asyncio.timeout(10):
            result = await serve_team_async(
                settings,
                clock,
                api_capture.diagnostics,
                api_capture.diagnostics.logger("api"),
                serving_deployment_preparer(clock),
                signals,
                team_factory=make_team,
            )

    assert result == SERVER_EXIT_SOFTWARE


@pytest.mark.asyncio
async def test_serving_signals_on_stop_drains_controller_immediately(
    tmp_path: Path,
) -> None:
    db_settings = _sqlite_settings(tmp_path / "sig.sqlite")
    database = Database(db_settings)
    clock = AuthorityClock()
    binding = TeamWorkerBindingSettings(
        worker_id="worker-1",
        incarnation_id="inc-1",
        execution_domain_id="domain-1",
    )
    controller = TeamServerController(database, "ns-1", binding, clock)
    controller.activate()
    signals = ServingSignals()
    loop = asyncio.get_running_loop()
    signals.on_stop = lambda: controller.drain_from_signal(loop)

    try:
        assert controller.confirmed() is True
        signals.stop(15, None)
        await asyncio.sleep(0)
    finally:
        await database.close()

    assert controller.confirmed() is False
    assert controller.stop_event.is_set() is True


def test_team_server_and_worker_import_cleanly_without_obstore() -> None:
    script = (
        "import sys\n"
        "class BlockObstore:\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname == 'obstore' or fullname.startswith('obstore.'):\n"
        "            raise ModuleNotFoundError('obstore blocked')\n"
        "        return None\n"
        "sys.meta_path.insert(0, BlockObstore())\n"
        "import kora.standalone.team_server\n"
        "import kora.standalone.team_http_worker_loop\n"
        "assert 'obstore' not in sys.modules\n"
    )

    result = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
async def test_action_reads_only_on_team_user_listener(
    tmp_path: Path,
    database: Database,
    api_capture: Capture,
    client: object,
    preparer: DeploymentPreparer,
) -> None:
    from fastapi import FastAPI
    from fastapi.routing import APIRoute

    from kora.api.console_assets import ConsoleAssets
    from kora.api.routes import RouteName
    from kora.plugins.authentication.oidc_identity import OidcClient
    from kora.standalone.agent_artifacts import AgentArtifacts
    from kora.standalone.team_authentication import team_routes
    from tests.db.seed import Seeder

    assert isinstance(client, OidcClient)
    tls = write_tls_material(tmp_path)
    env = _base_server_env(tmp_path, tls, 8443)
    settings = read_team_server_settings(
        env, host="127.0.0.1", port=8443, worker_port=8444
    )
    clock = AuthorityClock()
    async with database.transaction() as writer:
        namespace_id = await Seeder(writer).namespace()
    async with httpx.AsyncClient(trust_env=False) as transport:
        team = team_routes(
            settings.origin,
            ConsoleAssets(b"doc", {}),
            database,
            clock,
            replace(
                client, redirect_uri=settings.origin + RouteName.OIDC_CALLBACK.value
            ),
            transport,
        )

        apps = build_team_server_apps(
            settings,
            database,
            namespace_id,
            AgentArtifacts(tmp_path / "storage"),
            clock,
            api_capture.diagnostics,
            preparer,
            team=team,
        )

    assert apps.worker is not None
    for exchange, expected in (
        (apps.primary, {RouteName.RUN_ACTIONS, RouteName.CONSOLE_ACTIONS}),
        (apps.worker, set[RouteName]()),
    ):
        framework = exchange.application
        assert isinstance(framework, FastAPI)
        assert {
            route.path
            for route in framework.routes
            if isinstance(route, APIRoute) and route.path.endswith("/actions")
        } == expected


@pytest.mark.asyncio
async def test_two_grants_can_pin_different_commits_of_the_same_checkout(
    tmp_path: Path,
) -> None:
    from kora.plugins.vcs.git.personal import WorktreeError
    from kora.standalone.personal_repositories import PersonalRepositories
    from tests.plugins.vcs.git_support import git
    from tests.plugins.vcs.test_personal_worktree import ATTEMPT, checkout

    home = tmp_path.resolve()
    profile, first = checkout(home)
    source = profile.repositories[0].source
    (source / "data").write_text("new rate\n")
    git(home, "commit", "-am", "Update freight rate", cwd=source)
    current = replace(first, repo="rates_current")
    trial = replace(
        current,
        repo="rates_trial",
        rev=git(home, "rev-parse", "HEAD", cwd=source),
        mcp=True,
    )
    projects = {
        request.repo: {"rev": request.rev, "mcp": request.mcp}
        for request in (current, trial)
    }
    server = read_team_server_settings(
        {
            **_base_server_env(home, write_tls_material(home), 8443),
            "KORA_TEAM_REPOSITORIES": json.dumps(projects),
        }
    )
    worker = PersonalRepositories.configured(
        json.dumps(
            {name: {**pin, "path": str(source)} for name, pin in projects.items()}
        ),
        "/bin",
        home,
        team=True,
    )
    stop = asyncio.Event()
    deadline = asyncio.get_running_loop().time() + 30

    for wrong in (replace(current, rev=trial.rev), replace(current, mcp=True)):
        with pytest.raises(WorktreeError):
            await worker.prepare(wrong, ATTEMPT, stop=stop, deadline=deadline)
    _, original = await worker.prepare(current, ATTEMPT, stop=stop, deadline=deadline)
    _, updated = await worker.prepare(
        trial, ATTEMPT[:-1] + "W", stop=stop, deadline=deadline
    )

    assert server.repository_grants == worker.projects
    assert (original.root / "data").read_text() == "original\n"
    assert (updated.root / "data").read_text() == "new rate\n"
    assert not original.mcp
    assert updated.mcp
    assert git(home, "rev-parse", "HEAD", cwd=original.root) == current.rev
    assert git(home, "rev-parse", "HEAD", cwd=updated.root) == trial.rev


def test_team_repository_grants_and_webhook_keys_are_server_settings(
    tmp_path: Path, api_capture: Capture
) -> None:
    from kora.ir.agent_workspace import RepositoryGrant
    from kora.standalone.webhook_keys import webhook_keys
    from tests.api.test_webhooks import BODY, MESSAGE, install, signed

    tls = write_tls_material(tmp_path)
    base = _base_server_env(tmp_path, tls, 8443)
    revision = "a" * 40
    projects = json.dumps({"site": {"rev": revision, "mcp": True}})
    keys = tmp_path / "keys"
    keys.mkdir(mode=0o700)
    binding = "01JWS57RAHZ4VMKKPX74TKJ9QF"
    install(keys, binding)
    headers = signed(AuthorityClock())
    data = MESSAGE.encode() + b"." + headers["webhook-timestamp"].encode() + b"." + BODY
    environment = {
        **base,
        "KORA_TEAM_OIDC_ISSUER": ISSUER,
        "KORA_TEAM_OIDC_AUTH_ENDPOINT": ISSUER + "/authorize",
        "KORA_TEAM_OIDC_TOKEN_ENDPOINT": ISSUER + "/token",
        "KORA_TEAM_OIDC_CLIENT_ID": "test-client",
        "KORA_TEAM_OIDC_PUBLIC_KEY_FILE": str(tls.ca_bundle),
        "KORA_TEAM_REPOSITORIES": projects,
        "KORA_TEAM_WEBHOOK_SECRETS": str(keys),
    }

    settings = read_team_server_settings(environment)
    fallback = read_team_server_settings({**base, "KORA_REPOSITORIES": projects})
    verify = webhook_keys(settings.webhook_secrets)

    assert settings.repository_grants == (RepositoryGrant("site", revision, True),)
    assert settings.repository_grants == fallback.repository_grants
    assert verify is not None
    assert verify(binding, data, headers["webhook-signature"], api_capture.scope)
    assert not verify(
        binding, data + b" ", headers["webhook-signature"], api_capture.scope
    )
    with pytest.raises(TeamServerConfigError, match="webhooks_require_oidc"):
        read_team_server_settings({**base, "KORA_TEAM_WEBHOOK_SECRETS": str(keys)})
    with pytest.raises(TeamServerConfigError, match="invalid_repositories"):
        read_team_server_settings(
            {**environment, "KORA_TEAM_REPOSITORIES": '{"site":{"rev":"HEAD"}}'}
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
async def test_team_server_reads_bound_docker_configuration_without_engine_access(
    case: TeamCase, tmp_path: Path, harness: TeamHarness
) -> None:
    from tests.team_authorization.test_team_docker_admission import docker_configuration

    tls = write_tls_material(tmp_path)
    config = docker_configuration(case, harness)
    path = tmp_path / "worker.json"
    path.write_text(config.model_dump_json())
    runtime = config.runtime
    environment = {
        **_base_server_env(tmp_path, tls, 8443),
        TEAM_WORKER_ID_ENV: runtime.worker_id,
        TEAM_WORKER_INCARNATION_ENV: runtime.incarnation_id,
        TEAM_WORKER_DOMAIN_ENV: runtime.execution_domain_id,
        TEAM_WORKER_HARNESS_ENV: config.harness,
        "KORA_TEAM_DOCKER_CONFIG": str(path),
    }

    settings = read_team_server_settings(environment)

    assert settings.worker_binding is not None
    assert settings.worker_binding.runtime == "docker"
    assert settings.worker_binding.docker == config
    with pytest.raises(TeamServerConfigError, match="invalid_docker_configuration"):
        read_team_server_settings(
            {**environment, TEAM_WORKER_DOMAIN_ENV: "another-domain"}
        )
    with pytest.raises(TeamServerConfigError, match="invalid_docker_configuration"):
        read_team_server_settings({**environment, "KORA_TEAM_WORKER_RUNTIME": "local"})
    with pytest.raises(TeamServerConfigError, match="invalid_docker_configuration"):
        read_team_server_settings(
            {
                **environment,
                TEAM_WORKER_HARNESS_ENV: "codex" if harness == "claude" else "claude",
            }
        )


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"KORA_WORKER_HARNESS": "pi"}, "invalid_harness"),
        ({"KORA_WORKER_EXECUTABLE": "relative"}, "invalid_worker_directory"),
        ({"KORA_PERSONAL_CLAUDE": "relative"}, "invalid_worker_directory"),
        ({"KORA_DATABASE_URL": "private"}, "forbidden_worker_credentials"),
        ({"AWS_SESSION_TOKEN": "private"}, "forbidden_worker_credentials"),
    ],
)
def test_claude_worker_refuses_conflicting_or_unsafe_settings(
    tmp_path: Path,
    api_capture: Capture,
    overrides: dict[str, str],
    reason: str,
) -> None:
    tls = write_tls_material(tmp_path)
    environment = {
        "KORA_URL": "https://127.0.0.1:8443",
        WORKER_AUTH_VARIABLE: BEARER,
        "KORA_WORKER_ID": "worker-1",
        "KORA_WORKER_INCARNATION_ID": "incarnation",
        "KORA_WORKER_EXECUTION_DOMAIN_ID": "domain-alpha",
        "KORA_CA_BUNDLE": str(tls.ca_bundle),
        "KORA_WORKER_AGENT_DIR": str(tmp_path),
        **overrides,
    }
    errors: list[str] = []

    code = run_worker_command(
        environment,
        api_capture.diagnostics,
        errors.append,
        runtime="local",
        claude=True,
    )

    assert code == WORKER_EXIT_CONFIG
    assert errors == [f"kora: worker startup refused ({reason})\n"]


@pytest.mark.asyncio
async def test_team_judge_validates_configuration_and_masks_the_token_while_serving(
    database: Database,
    api_capture: Capture,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with database.transaction() as writer:
        namespace_id = await Seeder(writer).namespace()
    clock = AuthorityClock()
    token = secrets.token_hex(16)
    environment = _base_server_env(tmp_path, write_tls_material(tmp_path), 8443) | {
        "KORA_REVIEW_JUDGE_URL": "https://judge.example/review",
        "KORA_REVIEW_JUDGE_MODEL": "test",
        "KORA_REVIEW_JUDGE_TOKEN": token,
    }
    registry = api_capture.diagnostics.registry
    settings = read_team_server_settings(environment)
    async with httpx.AsyncClient(trust_env=False) as transport:
        team = team_routes(
            settings.origin,
            ConsoleAssets(b"<html><head></head></html>", {}),
            database,
            clock,
            replace(
                client, redirect_uri=settings.origin + RouteName.OIDC_CALLBACK.value
            ),
            transport,
        )

        with pytest.raises(
            TeamServerConfigError, match="invalid_review_judge"
        ) as failure:
            read_team_server_settings(
                environment | {"KORA_REVIEW_JUDGE_URL": "https://localhost"}
            )
        apps = build_team_server_apps(
            settings,
            database,
            namespace_id,
            AgentArtifacts(tmp_path / "artifacts"),
            clock,
            api_capture.diagnostics,
            preparer,
            team=team,
        )
        framework = apps.primary.application
        assert isinstance(framework, FastAPI)
        async with framework.router.lifespan_context(framework):
            masked = registry.mask("Bearer " + token)

    assert token not in str(failure.value)
    assert token not in repr(settings.review_provider)
    assert masked == "Bearer [redacted]"
    assert registry.mask(token) == token
