import json
import socket
from base64 import b64encode
from dataclasses import dataclass, replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from stat import S_IMODE

import httpx
import pytest
from sqlalchemy import update

from kora.api.console_assets import ConsoleAssets
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.authentication import authentication_context
from kora.conformance.capture import Capture
from kora.db.tables import attempt_patch_payload, run
from kora.db.team_authentication import TeamDirectory
from kora.models.run_patches import PATCH_CHUNK_BYTES
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.plugins.authentication.team_credentials import TeamCredentials
from kora.protocols.authentication import AuthenticationContext, Principal, RequestInfo
from kora.standalone.team_authentication import team_routes
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, lifespan, storage_dir
from tests.api.test_console_sessions import ORIGIN, SAME_ORIGIN
from tests.cli.process import kora
from tests.client.support import write_tls_material
from tests.db.seed import START, Seeder
from tests.db.test_attempt_patches import save_bytes
from tests.engine.graph_output_cases import child
from tests.mcp.session import start
from tests.plugins.authentication.test_oidc import SUBJECT, client, signer
from tests.team_authorization.test_team_browser import CALLBACK
from tests.team_authorization.test_team_clients import pair, serve
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]

DATA = b"diff --git a/invoice b/invoice\n+private-receipt\x00\n"
ENCODED = b64encode(DATA).decode()


@dataclass(frozen=True)
class Saved:
    run: str
    attempt: str
    empty: str
    old: str
    other: str

    @property
    def path(self) -> str:
        return f"/api/v1/namespaces/default/runs/run_{self.run}/patches"

    @property
    def query(self) -> dict[str, str]:
        return {"attempt_id": "att_" + self.attempt, "offset": "0"}


async def save(case: TeamCase, data: bytes = DATA) -> Saved:
    ns = case.service.namespace_id
    async with case.service.database.transaction() as writer:
        seed = Seeder(writer)
        graph = await seed.graph(ns, "invoices")
        version = await seed.graph_version(graph)
        run_id = await seed.run(ns, graph, version, needs_scheduling=False)
        other = await seed.run(ns, graph, version, needs_scheduling=False)
        node = await seed.node(run_id, "repair", "succeeded")
        first = await seed.attempt(node, "succeeded")
        second = await seed.attempt(node, "succeeded", 2)
        third = await seed.attempt(node, "succeeded", 3)
        await save_bytes(writer, first, data)
        await save_bytes(writer, second, b"")
        await save_bytes(writer, third, b"local", store=False)
        await writer.execute(
            update(run)
            .where(run.c.id == run_id)
            .values(
                status="failed",
                finished_at=START,
                retention_version=1,
                retention={"transcripts": "1d", "artifact_payloads": "30d"},
            )
        )
    return Saved(run_id, first, second, third, other)


@pytest.mark.asyncio
async def test_patch_scope_and_console_pages_for_earlier_success(
    case: TeamCase,
) -> None:
    saved = await save(case)
    path = saved.path
    query = saved.query
    async with case.open() as (_, browser):
        operator = await case.login(browser, SUBJECT)
        stranger = await case.login(browser, "stranger")
        viewer = await case.login(browser, "colleague")

        brief = await browser.get(path, headers=operator)
        forbidden = await browser.get(path, headers=operator, params=query)
        foreign = await browser.get(path, headers=stranger, params=query)
        public = await browser.get(path, params=query)
        listed = await browser.get(path, headers=viewer)
        page = await browser.get(path, headers=viewer, params=query)
        console = await browser.get(
            "/console" + path, headers=SAME_ORIGIN, params=query
        )
        cross_site = await browser.get(
            "/console" + path, headers={"sec-fetch-site": "cross-site"}, params=query
        )
        empty = await browser.get(
            path, headers=viewer, params={**query, "attempt_id": "att_" + saved.empty}
        )
        local = await browser.get(
            path, headers=viewer, params={**query, "attempt_id": "att_" + saved.old}
        )
        wrong = await browser.get(
            path.replace(saved.run, saved.other), headers=viewer, params=query
        )

    assert page.status_code == console.status_code == listed.status_code == 200
    assert page.json() == console.json()
    assert page.json()["chunk"] == {
        "data_base64": ENCODED,
        "offset": 0,
        "next_offset": None,
    }
    assert empty.status_code == 200
    assert empty.json()["chunk"] == {
        "data_base64": "",
        "offset": 0,
        "next_offset": None,
    }
    assert public.status_code == 401
    assert forbidden.status_code == cross_site.status_code == 403
    assert foreign.status_code == wrong.status_code == local.status_code == 404
    assert brief.status_code == 200
    assert [row["availability"] for row in brief.json()["items"]] == [
        "restricted",
        "restricted",
        "worker_only",
    ]
    assert [row["availability"] for row in listed.json()["items"]] == [
        "available",
        "available",
        "worker_only",
    ]
    assert listed.json()["items"][0]["sha256"] == sha256(DATA).hexdigest()
    assert listed.json()["items"][1]["empty"] is True
    for response in (
        brief,
        forbidden,
        foreign,
        public,
        listed,
        cross_site,
        local,
        wrong,
    ):
        assert ENCODED not in response.text
        assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_invalid_page_and_hidden_trial_are_never_exported(case: TeamCase) -> None:
    saved = await save(case)
    path = saved.path
    options = f"attempt_id=att_{saved.attempt}"
    forms = [
        options,
        "offset=0",
        options + "&offset=0&offset=0",
        options + "&offset=1",
        options + "&offset=00",
        options + "&offset=196608",
        options + "&offset=-1",
        "attempt_id=not-an-attempt&offset=0",
        "limit=1",
        "a" * 257,
    ]
    async with case.open() as (_, browser):
        viewer = await case.login(browser, "colleague")

        refused = [await browser.get(path + "?" + q, headers=viewer) for q in forms]
        refused.append(
            await browser.request(
                "GET", path, headers=viewer, params=saved.query, content=b"x"
            )
        )
        async with case.service.database.transaction() as writer:
            await writer.execute(
                update(run)
                .where(run.c.id == saved.run)
                .values(idempotency_key="experiment hidden")
            )
        hidden = await browser.get(path, headers=viewer)
        page = await browser.get(path, headers=viewer, params=saved.query)

    assert [reply.status_code for reply in refused] == [422] * len(refused)
    assert hidden.status_code == page.status_code == 404
    assert all(ENCODED not in reply.text for reply in [*refused, hidden, page])


@pytest.mark.asyncio
async def test_patch_bytes_expire_before_cleanup_and_corruption_is_refused(
    case: TeamCase,
) -> None:
    saved = await save(case)
    async with case.open() as (_, browser):
        viewer = await case.login(browser, "colleague")
        async with case.service.database.transaction() as writer:
            await writer.execute(
                update(attempt_patch_payload)
                .where(attempt_patch_payload.c.attempt_id == saved.attempt)
                .values(payload=bytes(len(DATA)))
            )

        corrupt = await browser.get(saved.path, params=saved.query, headers=viewer)
        async with case.service.database.transaction() as writer:
            await writer.execute(
                update(run)
                .where(run.c.id == saved.run)
                .values(finished_at=START - timedelta(days=1))
            )
        missing = await browser.get(saved.path, params=saved.query, headers=viewer)
        metadata = await browser.get(saved.path, headers=viewer)

    assert corrupt.status_code == 503
    assert corrupt.json()["error"]["code"] == "API011"
    assert missing.status_code == 404
    assert ENCODED not in missing.text + corrupt.text
    assert [row["availability"] for row in metadata.json()["items"]] == [
        "expired",
        "expired",
        "worker_only",
    ]


@pytest.mark.asyncio
async def test_only_finished_stored_patches_require_a_versioned_policy(
    case: TeamCase,
) -> None:
    saved = await save(case)
    database = case.service.database
    async with case.open() as (_, browser):
        viewer = await case.login(browser, "colleague")
        async with database.transaction() as writer:
            await writer.execute(
                update(run)
                .where(run.c.id == saved.run)
                .values(status="running", finished_at=None)
            )
            await writer.execute(
                update(run)
                .where(run.c.id == saved.other)
                .values(
                    status="succeeded",
                    finished_at=START,
                    retention_version=None,
                    retention={},
                )
            )

        active = await browser.get(saved.path, headers=viewer, params=saved.query)
        legacy = await browser.get(
            saved.path.replace(saved.run, saved.other), headers=viewer
        )

    assert active.status_code == legacy.status_code == 200
    assert active.json()["chunk"]["data_base64"] == ENCODED
    assert legacy.json()["items"] == []
    assert legacy.json()["chunk"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "expected"), [("revoke", 403), ("expire", 404), ("remove", 503)]
)
async def test_page_rechecks_current_authority_and_retention(
    case: TeamCase,
    api_capture: Capture,
    directory: TeamDirectory,
    preparer: DeploymentPreparer,
    client: OidcClient,
    change: str,
    expected: int,
) -> None:
    saved = await save(case)
    service = case.service
    database = service.database
    checked: list[bool] = []

    class Refresh(TeamCredentials):
        async def authenticate(
            self, request: RequestInfo, ctx: AuthenticationContext
        ) -> Principal:
            checked.append(request.requires_current_authority)
            if len(checked) == 2:
                async with database.transaction() as writer:
                    if change == "revoke":
                        await writer.execute(
                            update(directory.membership)
                            .where(directory.membership.c.owner_id == case.colleague)
                            .values(transcripts=False)
                        )
                    elif change == "expire":
                        await writer.execute(
                            update(run)
                            .where(run.c.id == saved.run)
                            .values(finished_at=START - timedelta(days=1))
                        )
                    else:
                        await writer.execute(
                            update(run)
                            .where(run.c.id == saved.run)
                            .values(retention_version=None, retention={})
                        )
            return await super().authenticate(request, ctx)

    credentials = Refresh(database, directory)
    token = await credentials.issue(
        case.colleague,
        "cli",
        replace(authentication_context(api_capture), clock=service.clock),
    )
    async with httpx.AsyncClient(trust_env=False) as transport:
        routes = team_routes(
            ORIGIN,
            ConsoleAssets(b"doc", {}),
            database,
            service.clock,
            replace(client, redirect_uri=ORIGIN + CALLBACK),
            transport,
        )
        app = await service.application(
            preparer, replace(routes, authenticator=credentials)
        )
        async with (
            lifespan(app),
            httpx.AsyncClient(
                base_url=ORIGIN, transport=httpx.ASGITransport(app=app), trust_env=False
            ) as browser,
        ):
            headers = {"authorization": "Bearer " + token.value}

            response = await browser.get(
                saved.path, headers=headers, params=saved.query
            )
            initial_checks = checked.copy()
            if change == "remove":
                repeated = await browser.get(
                    saved.path, headers=headers, params=saved.query
                )
                listing = await browser.get(saved.path, headers=headers)

                assert (repeated.status_code, listing.status_code) == (503, 503)
                assert ENCODED not in repeated.text + listing.text
                assert "availability" not in listing.text

    assert initial_checks == [True, True]
    assert response.status_code == expected
    assert ENCODED not in response.text
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_saved_patch_across_https_clients(
    case: TeamCase,
    api_capture: Capture,
    tmp_path: Path,
    client: OidcClient,
    preparer: DeploymentPreparer,
) -> None:
    last = 2 * PATCH_CHUNK_BYTES
    data = bytes(last) + DATA
    saved = await save(case, data)
    run_id = "run_" + saved.run
    identity = "att_" + saved.attempt
    tls = write_tls_material(tmp_path)
    output = tmp_path.resolve() / "verified.patch"
    async with case.open() as (_, browser):
        await case.login(browser, "colleague")
        cli, mcp = await pair(browser)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"https://127.0.0.1:{listener.getsockname()[1]}"
        async with httpx.AsyncClient(trust_env=False) as transport:
            routes = team_routes(
                origin,
                ConsoleAssets(b"doc", {}),
                case.service.database,
                case.service.clock,
                replace(client, redirect_uri=origin + CALLBACK),
                transport,
            )
            application = await case.service.application(preparer, routes)
            async with serve(application, listener, tls) as access:
                common = {"KORA_URL": origin, "KORA_CA_BUNDLE": str(tls.authority)}
                env = {**common, "KORA_NAMESPACE": "default", "KORA_TOKEN": cli.token}
                session = await start(
                    {**common, "KORA_MCP_TOKEN": mcp.token}, "operating"
                )
                args = ["patches", run_id, "--json"]
                target = [*args, "--attempt", identity]

                try:
                    async with KoraClient(
                        origin, cli.token, ca_bundle=tls.authority
                    ) as sdk:
                        listing = await sdk.list_run_patches("default", run_id)
                        received = await sdk.download_run_patch(
                            "default", run_id, attempt_id=identity
                        )
                        page = await sdk.list_run_patches(
                            "default", run_id, attempt_id=identity, offset=last
                        )
                    cli_list = await kora(args, env)
                    cli_page = await kora([*target, "--offset", str(last)], env)
                    receipt = await kora([*target, "--output", str(output)], env)
                    tools = [
                        await session.request(
                            "tools/call",
                            {
                                "name": "kora_patches",
                                "arguments": {
                                    "namespace": "default",
                                    "run_id": run_id,
                                    **selection,
                                },
                            },
                        )
                        for selection in ({}, {"attempt_id": identity, "offset": last})
                    ]
                finally:
                    status, stderr = await session.close()
        logs = json.dumps(api_capture.finish()) + access.getvalue()

    assert status == cli_list.code == cli_page.code == receipt.code == 0
    assert listing.document == json.loads(cli_list.stdout)
    assert page.document == json.loads(cli_page.stdout)
    for reply, document in zip(tools, (listing.document, page.document), strict=True):
        assert child(reply, "result", "structuredContent") == document
    assert page.response.chunk is not None
    assert page.response.chunk.decode() == DATA
    assert json.loads(receipt.stdout) == received.summary.model_dump(mode="json")
    assert received.summary.sha256 == sha256(data).hexdigest()
    assert received.data == data == output.read_bytes()
    assert S_IMODE(output.stat().st_mode) == 0o600
    for value in (ENCODED, "private-receipt", cli.token, mcp.token):
        assert value not in logs
        assert value.encode() not in stderr + receipt.stdout + cli_list.stdout
