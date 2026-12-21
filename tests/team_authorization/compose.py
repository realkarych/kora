import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path
from unittest.mock import create_autospec

import httpx
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from httpx import AsyncClient
from obstore.store import S3Store
from sqlalchemy import select, update

from kora.api.console_assets import ConsoleAssets
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.connection import Database, DatabaseSettings
from kora.db.migrations import upgrade_database
from kora.db.tables import run
from kora.db.team_authentication import TeamDirectory
from kora.models.run_result import RunResult
from kora.models.worker_claims import WorkerClaim
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.plugins.storage.s3_objects import S3Objects
from kora.protocols.common import ProtocolContext
from kora.protocols.storage_models import ContentRef, StorageIdentity
from kora.standalone.agent_artifacts import AgentArtifacts
from kora.standalone.team_authentication import team_routes
from kora.standalone.team_service import TeamService
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, lifespan, storage_dir
from tests.api.test_console_sessions import ORIGIN
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import (
    ISSUER,
    SUBJECT,
    client,
    issued,
    signer,
)
from tests.support.databases import PostgresServer
from tests.team_authorization.test_team_browser import (
    CALLBACK,
    CODE,
    LOGIN,
    sign_in_query,
)
from tests.team_authorization.test_team_clients import pair
from tests.team_authorization.test_team_worker import ANSWER, TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.fixture
def database_settings() -> DatabaseSettings:
    server = PostgresServer("postgres", 5432, os.environ["TEST_DATABASE_PASSWORD"])
    return server.settings_for("kora")


@pytest.fixture
def initialized(database_settings: DatabaseSettings) -> None:
    asyncio.run(upgrade_database(database_settings))


class VersionedCopies(AgentArtifacts):
    def __init__(self, root: Path, namespace: str) -> None:
        super().__init__(root)
        store = S3Store(
            "artifacts",
            endpoint="http://objects:9000",
            region="us-east-1",
            access_key_id=os.environ["TEST_ACCESS"],
            secret_access_key=os.environ["TEST_SECRET"],
            conditional_put="etag",
            client_options={"allow_http": True, "timeout": "5s"},
            retry_config={"max_retries": 0},
        )
        self.objects = S3Objects(
            store,
            StorageIdentity(version=1, store_id=os.environ["TEST_STORE"]),
            namespace,
        )
        self.copies: list[str] = []
        self.reads: list[ContentRef] = []

    async def _publish(
        self,
        ctx: ProtocolContext,
        claim: WorkerClaim,
        name: str,
        contract: str,
        payload: bytes,
    ) -> ContentRef:
        source = await super()._publish(ctx, claim, name, contract, payload)
        copied = await self.objects.copy(ctx, source, payload)
        assert copied == await self.objects.copy(ctx, source, payload)
        self.copies.append(name)
        return copied

    async def _content(
        self, ctx: ProtocolContext, content: ContentRef, size: int, payload_digest: str
    ) -> bytes:
        assert content.total_size == size
        assert content.address.payload_digest == "sha256:" + payload_digest
        self.reads.append(content)
        return await self.objects.read(ctx, content)


@pytest.mark.asyncio
@pytest.mark.usefixtures("initialized")
async def test_publish(case: TeamCase) -> None:
    original = case.service
    storage = VersionedCopies(Path("/staging/source"), original.namespace_id)
    service = TeamService(
        original.database,
        original.namespace_id,
        storage,
        original.clock,
        original.diagnostics,
    )
    team = replace(case, service=service)
    async with team.open() as (worker, browser):
        operator = await team.login(browser, SUBJECT)
        viewer = await team.login(browser, "colleague")
        _, version = await team.publish(browser, operator)
        run_id = await team.start(browser, operator, version)

        async with asyncio.timeout(30):
            await worker.run_once()
        response = await browser.get(
            f"/api/v1/namespaces/default/runs/{run_id}/result", headers=viewer
        )

        assert response.status_code == 200
        saved = RunResult.model_validate_json(response.content)
        assert saved.output == ANSWER
        assert saved.graph_version_id == version
        assert saved.run_id == run_id
        assert storage.copies == ["request", "summary", "session"]
        assert team.runner.turns == 1
    assert service.execution is None


@dataclass(frozen=True)
class Restarted:
    browser: AsyncClient
    login: Callable[[str], Awaitable[dict[str, str]]]
    storage: VersionedCopies
    run_id: str
    namespace_id: str
    version: str
    owner: str

    @property
    def path(self) -> str:
        return f"/api/v1/namespaces/default/runs/{self.run_id}/result"


@pytest_asyncio.fixture
async def restarted(
    database: Database,
    directory: TeamDirectory,
    storage_dir: Path,
    api_capture: Capture,
    client: OidcClient,
    signer: RSAPrivateKey,
    preparer: DeploymentPreparer,
) -> AsyncIterator[Restarted]:
    async with database.read_snapshot() as reader:
        row = (
            await reader.execute(
                select(run.c.id, run.c.namespace_id, run.c.graph_version_id)
            )
        ).one()
        owner = await directory.owner(reader, ISSUER, "colleague")
    assert owner is not None
    run_id = "run_" + row.id
    clock = AuthorityClock()
    storage = VersionedCopies(storage_dir / "empty", row.namespace_id)
    service = TeamService(
        database, row.namespace_id, storage, clock, api_capture.diagnostics
    )
    transport = create_autospec(AsyncClient, instance=True)
    team = team_routes(
        ORIGIN,
        ConsoleAssets(b"doc", {}),
        database,
        clock,
        replace(client, redirect_uri=ORIGIN + CALLBACK),
        transport,
    )
    app = await service.application(preparer, team)
    async with (
        lifespan(app),
        AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as browser,
    ):

        async def login(subject: str) -> dict[str, str]:
            query = sign_in_query(await browser.get(LOGIN))
            transport.send.return_value = httpx.Response(
                200, json=issued(signer, query["nonce"], {"sub": subject})
            )
            callback = await browser.get(
                CALLBACK, params={"state": query["state"], "code": CODE}
            )
            assert callback.status_code == 303
            token, _ = await pair(browser)
            return {"authorization": "Bearer " + token.token}

        yield Restarted(
            browser,
            login,
            storage,
            run_id,
            row.namespace_id,
            "gv_" + row.graph_version_id,
            owner,
        )

    assert not (storage_dir / "empty").exists()


@pytest.mark.asyncio
async def test_unavailable(restarted: Restarted) -> None:
    viewer = await restarted.login("colleague")

    response = await restarted.browser.get(restarted.path, headers=viewer)

    assert response.status_code == 503
    assert len(restarted.storage.reads) == 1
    assert b"objects:9000" not in response.content
    assert os.environ["TEST_SECRET"].encode() not in response.content


@pytest.mark.asyncio
async def test_reopen(
    restarted: Restarted,
    database: Database,
    directory: TeamDirectory,
) -> None:
    browser, path = restarted.browser, restarted.path
    viewer = await restarted.login("colleague")
    other = await restarted.login("stranger")
    limited = await restarted.login(SUBJECT)

    denied = await browser.get(path, headers=other)
    restricted = await browser.get(path, headers=limited)
    before = len(restarted.storage.reads)
    response = await browser.get(path, headers=viewer)
    async with database.transaction() as writer:
        await writer.execute(
            update(directory.membership)
            .where(
                directory.membership.c.owner_id == restarted.owner,
                directory.membership.c.namespace_id == restarted.namespace_id,
            )
            .values(transcripts=False)
        )
    revoked = await browser.get(path, headers=viewer)

    assert denied.status_code == 404
    assert denied.json()["error"]["code"] == "API001"
    assert restricted.status_code == revoked.status_code == 403
    assert before == 0
    assert response.status_code == 200
    assert len(restarted.storage.reads) == 2
    result = RunResult.model_validate_json(response.content)
    assert result.run_id == restarted.run_id
    assert result.graph_version_id == restarted.version
    assert result.output == ANSWER
    assert result.usage[0].output_tokens == 10
