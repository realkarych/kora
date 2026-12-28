import json
import socket
import ssl
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import insert, select

from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.team_admin_routes import TeamAdminRoutes, parse_instance_admins
from kora.api.team_routes import TokenReceipt
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.identifiers import IdentifierGenerator
from kora.db.tables import event, team_identity, team_membership
from kora.engine.graph_accounts import GraphAccounts
from kora.ir.json import JsonObject
from kora.models.team_admin import (
    AdminIdentitiesCommand,
    AdminMembersCommand,
    AdminTokensCommand,
    IdentityRecord,
    MemberRecord,
)
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.standalone.team_authentication import team_routes
from tests.api.deployment_cases import HARNESS, preparer
from tests.api.support import RequestIds, api_capture, deployment_services, lifespan
from tests.cli.process import kora
from tests.client.support import write_tls_material
from tests.db.seed import Seeder
from tests.engine.graph_output_cases import child
from tests.mcp.session import start
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import (
    ISSUER,
    SUBJECT,
    client,
    issued,
    signer,
)
from tests.team_authorization.test_team_browser import (
    CALLBACK,
    CODE,
    LOGIN,
    TOKENS,
    mutation,
    sign_in_query,
)
from tests.team_authorization.test_team_clients import serve

__all__ = ["api_capture", "client", "preparer", "signer"]

NAMESPACE = "team_ns"
GRAPH = "report"
ORIGIN = "https://127.0.0.1:8443"
INSTANCE_ADMIN_RAW = json.dumps([{"issuer": ISSUER, "subject": SUBJECT}])


@dataclass(frozen=True)
class SeededTeam:
    namespace_id: str
    graph_id: str
    admin_owner: str
    viewer_owner: str
    clock: AuthorityClock


async def seed_team(database: Database, clock: AuthorityClock) -> SeededTeam:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns_id = await seed.namespace(NAMESPACE)
        graph_id = await seed.graph(ns_id, GRAPH)
        admin_owner = seed.new_id()
        viewer_owner = seed.new_id()
        now = clock.now()
        await writer.execute(
            insert(team_identity).values(
                [
                    {
                        "id": admin_owner,
                        "issuer": ISSUER,
                        "subject": SUBJECT,
                        "enabled": True,
                        "created_at": now,
                        "updated_at": now,
                    },
                    {
                        "id": viewer_owner,
                        "issuer": ISSUER,
                        "subject": "viewer-sub",
                        "enabled": True,
                        "created_at": now,
                        "updated_at": now,
                    },
                ]
            )
        )
        await writer.execute(
            insert(team_membership).values(
                [
                    {
                        "owner_id": admin_owner,
                        "namespace_id": ns_id,
                        "viewer": True,
                        "operator": True,
                        "editor": True,
                        "admin": True,
                        "transcripts": True,
                        "approve": False,
                        "created_at": now,
                        "updated_at": now,
                    },
                    {
                        "owner_id": viewer_owner,
                        "namespace_id": ns_id,
                        "viewer": True,
                        "operator": False,
                        "editor": False,
                        "admin": False,
                        "transcripts": False,
                        "approve": False,
                        "created_at": now,
                        "updated_at": now,
                    },
                ]
            )
        )
    return SeededTeam(ns_id, graph_id, admin_owner, viewer_owner, clock)


async def issue_token(
    browser: AsyncClient,
    responses: list[httpx.Response],
    signer: RSAPrivateKey,
    subject: str,
    purpose: str = "cli",
) -> TokenReceipt:
    query = sign_in_query(await browser.get(LOGIN))
    responses.append(
        httpx.Response(200, json=issued(signer, query["nonce"], {"sub": subject}))
    )
    signed_in = await browser.get(
        CALLBACK, params={"state": query["state"], "code": CODE}
    )
    assert signed_in.status_code == 303
    created = await browser.post(
        TOKENS, headers=mutation(browser), json={"purpose": purpose}
    )
    assert created.status_code == 201
    return TokenReceipt.model_validate_json(created.content)


@asynccontextmanager
async def admin_app(
    database: Database,
    api_capture: Capture,
    client: OidcClient,
    clock: AuthorityClock,
    preparer: DeploymentPreparer,
    allowlist_raw: str | None = INSTANCE_ADMIN_RAW,
    origin: str = ORIGIN,
    max_memberships: int = 10_000,
) -> AsyncGenerator[tuple[AsyncClient, list[httpx.Response]]]:
    responses: list[httpx.Response] = []
    transport = AsyncClient(
        transport=httpx.MockTransport(lambda _request: responses.pop(0)),
        trust_env=False,
    )
    team = team_routes(
        origin,
        ConsoleAssets(b"doc", {}),
        database,
        clock,
        replace(client, redirect_uri=origin + CALLBACK),
        transport,
    )
    routes = TeamAdminRoutes(
        database,
        clock,
        IdentifierGenerator(clock.now),
        parse_instance_admins(allowlist_raw),
        max_memberships=max_memberships,
    )
    app = create_application(
        team.authenticator,
        api_capture.diagnostics,
        clock,
        RequestIds(),
        deployment_services(database, preparer, HARNESS),
        team=team,
        team_admin=routes,
    )
    async with (
        transport,
        lifespan(app),
        AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=origin,
            trust_env=False,
        ) as browser,
    ):
        yield browser, responses


def test_parse_instance_admins_validation() -> None:
    empty = parse_instance_admins(None)
    blank = parse_instance_admins("")
    valid = parse_instance_admins(INSTANCE_ADMIN_RAW)

    assert empty == frozenset()
    assert blank == frozenset()
    assert valid == frozenset({(ISSUER, SUBJECT)})
    for bad in (
        "not-json",
        '[{"issuer":"http://idp.example.test","subject":"a"}]',
        '[{"issuer":"https://idp.example.test:99999","subject":"a"}]',
        '[{"issuer":"https://idp.example.test:abc","subject":"a"}]',
        '[{"issuer":"https://idp.example.test","subject":"a","extra":true}]',
        '{"issuer":"https://idp.example.test","subject":"a"}',
    ):
        with pytest.raises(
            ValueError, match="Invalid instance admin configuration."
        ) as error:
            parse_instance_admins(bad)
        assert "idp.example.test" not in str(error.value)


@pytest.mark.asyncio
async def test_admin_membership_privacy_last_admin_and_audit(
    database: Database,
    api_capture: Capture,
    client: OidcClient,
    signer: RSAPrivateKey,
    preparer: DeploymentPreparer,
) -> None:
    clock = AuthorityClock()
    seeded = await seed_team(database, clock)
    async with admin_app(database, api_capture, client, clock, preparer) as (
        browser,
        transport,
    ):
        admin = await issue_token(browser, transport, signer, SUBJECT)
        viewer = await issue_token(browser, transport, signer, "viewer-sub")
        admin_h = {"authorization": "Bearer " + admin.token}
        viewer_h = {"authorization": "Bearer " + viewer.token}
        base = f"/api/v1/namespaces/{NAMESPACE}/memberships"

        unauth = await browser.get(base)
        denied = await browser.get(base, headers=viewer_h)
        listed = await browser.get(base, headers=admin_h)
        demote_last = await browser.put(
            f"{base}/{seeded.admin_owner}",
            headers=admin_h,
            json={
                "viewer": True,
                "operator": True,
                "editor": True,
                "admin": False,
                "transcripts": True,
                "approve": False,
            },
        )
        delete_last = await browser.delete(
            f"{base}/{seeded.admin_owner}", headers=admin_h
        )
        promote_viewer = await browser.put(
            f"{base}/{seeded.viewer_owner}",
            headers=admin_h,
            json={
                "viewer": True,
                "operator": True,
                "editor": False,
                "admin": True,
                "transcripts": False,
                "approve": False,
            },
        )
        demote_first = await browser.put(
            f"{base}/{seeded.admin_owner}",
            headers=admin_h,
            json={
                "viewer": True,
                "operator": True,
                "editor": True,
                "admin": False,
                "transcripts": True,
                "approve": False,
            },
        )
        remove_demoted = await browser.delete(
            f"{base}/{seeded.admin_owner}", headers=viewer_h
        )
        async with database.read_snapshot() as reader:
            audit_rows = (
                (
                    await reader.execute(
                        select(event.c.kind, event.c.namespace_id, event.c.payload)
                        .where(event.c.namespace_id == seeded.namespace_id)
                        .order_by(event.c.id)
                    )
                )
                .mappings()
                .all()
            )

    assert unauth.status_code == 401
    assert denied.status_code == 403
    assert listed.status_code == 200
    assert unauth.headers["cache-control"] == "no-store"
    assert denied.headers["cache-control"] == "no-store"
    assert listed.headers["cache-control"] == "no-store"
    assert ISSUER not in listed.text
    assert SUBJECT not in listed.text
    assert "viewer-sub" not in listed.text
    assert listed.json()["members"] == [
        {
            "owner_id": seeded.admin_owner,
            "enabled": True,
            "viewer": True,
            "operator": True,
            "editor": True,
            "admin": True,
            "transcripts": True,
            "approve": False,
        },
        {
            "owner_id": seeded.viewer_owner,
            "enabled": True,
            "viewer": True,
            "operator": False,
            "editor": False,
            "admin": False,
            "transcripts": False,
            "approve": False,
        },
    ]
    assert demote_last.status_code == 409
    assert demote_last.headers["cache-control"] == "no-store"
    assert delete_last.status_code == 409
    assert delete_last.headers["cache-control"] == "no-store"
    assert promote_viewer.status_code == 200
    assert demote_first.status_code == 200
    assert remove_demoted.status_code == 204
    assert remove_demoted.headers["cache-control"] == "no-store"
    assert [row["kind"] for row in audit_rows] == [
        "team.membership.updated",
        "team.membership.updated",
        "team.membership.removed",
    ]
    assert ISSUER not in json.dumps([dict(row) for row in audit_rows])
    assert SUBJECT not in json.dumps([dict(row) for row in audit_rows])


@pytest.mark.asyncio
async def test_admin_membership_enforces_max_memberships(
    database: Database,
    api_capture: Capture,
    client: OidcClient,
    signer: RSAPrivateKey,
    preparer: DeploymentPreparer,
) -> None:
    clock = AuthorityClock()
    seeded = await seed_team(database, clock)
    async with database.transaction() as writer:
        seed = Seeder(writer)
        second_ns = await seed.namespace("second_ns")
        await writer.execute(
            insert(team_membership).values(
                owner_id=seeded.admin_owner,
                namespace_id=second_ns,
                viewer=True,
                operator=False,
                editor=False,
                admin=True,
                transcripts=False,
                approve=False,
                created_at=clock.now(),
                updated_at=clock.now(),
            )
        )
    async with admin_app(
        database, api_capture, client, clock, preparer, max_memberships=1
    ) as (
        browser,
        transport,
    ):
        admin = await issue_token(browser, transport, signer, SUBJECT)
        admin_h = {"authorization": "Bearer " + admin.token}

        overflow = await browser.put(
            f"/api/v1/namespaces/second_ns/memberships/{seeded.viewer_owner}",
            headers=admin_h,
            json={
                "viewer": True,
                "operator": False,
                "editor": False,
                "admin": False,
                "transcripts": False,
                "approve": False,
            },
        )

    assert overflow.status_code == 409
    assert overflow.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_admin_identities_disabled_blocking_and_token_revoke(
    database: Database,
    api_capture: Capture,
    client: OidcClient,
    signer: RSAPrivateKey,
    preparer: DeploymentPreparer,
) -> None:
    clock = AuthorityClock()
    seeded = await seed_team(database, clock)
    new_subject = "carol-secret-sub"
    missing_token = IdentifierGenerator(clock.now).new()
    async with admin_app(database, api_capture, client, clock, preparer) as (
        browser,
        transport,
    ):
        admin = await issue_token(browser, transport, signer, SUBJECT)
        viewer = await issue_token(browser, transport, signer, "viewer-sub")
        admin_h = {"authorization": "Bearer " + admin.token}
        viewer_h = {"authorization": "Bearer " + viewer.token}

        non_instance = await browser.post(
            "/api/v1/admin/identities",
            headers=viewer_h,
            json={"issuer": ISSUER, "subject": new_subject},
        )
        created = await browser.post(
            "/api/v1/admin/identities",
            headers=admin_h,
            json={"issuer": ISSUER, "subject": new_subject, "enabled": True},
        )
        duplicate = await browser.post(
            "/api/v1/admin/identities",
            headers=admin_h,
            json={"issuer": ISSUER, "subject": new_subject},
        )
        owner_id = created.json()["owner_id"]
        disabled = await browser.patch(
            f"/api/v1/admin/identities/{seeded.viewer_owner}",
            headers=admin_h,
            json={"enabled": False},
        )
        blocked_viewer = await browser.get(
            f"/api/v1/namespaces/{NAMESPACE}/memberships", headers=viewer_h
        )
        missing_identity = await browser.patch(
            f"/api/v1/admin/identities/{missing_token}",
            headers=admin_h,
            json={"enabled": False},
        )
        revoked_active = await browser.delete(
            f"/api/v1/admin/tokens/{viewer.token_id}", headers=admin_h
        )
        revoked_again = await browser.delete(
            f"/api/v1/admin/tokens/{viewer.token_id}", headers=admin_h
        )
        revoked_missing = await browser.delete(
            f"/api/v1/admin/tokens/{missing_token}", headers=admin_h
        )
        reenabled = await browser.patch(
            f"/api/v1/admin/identities/{seeded.viewer_owner}",
            headers=admin_h,
            json={"enabled": True},
        )
        async with database.read_snapshot() as reader:
            events_in_db = (await reader.execute(select(event))).all()
    diagnostics = json.dumps(api_capture.finish())

    assert non_instance.status_code == 403
    assert created.status_code == 201
    assert created.headers["cache-control"] == "no-store"
    assert created.json() == {"owner_id": owner_id, "enabled": True}
    assert duplicate.status_code == 409
    assert disabled.status_code == 200
    assert disabled.json() == {"owner_id": seeded.viewer_owner, "enabled": False}
    assert blocked_viewer.status_code == 401
    assert missing_identity.status_code == 404
    assert revoked_active.status_code == 204
    assert revoked_again.status_code == 204
    assert revoked_missing.status_code == 204
    assert revoked_missing.headers["cache-control"] == "no-store"
    assert reenabled.status_code == 200
    assert events_in_db == []
    assert "admin.team.outcome" in diagnostics
    for sensitive in (
        ISSUER,
        SUBJECT,
        new_subject,
        owner_id,
        seeded.viewer_owner,
        viewer.token_id,
        viewer.token,
        missing_token,
    ):
        assert sensitive not in diagnostics


@pytest.mark.asyncio
async def test_admin_graph_account_supersedes_revision(
    database: Database,
    api_capture: Capture,
    client: OidcClient,
    signer: RSAPrivateKey,
    preparer: DeploymentPreparer,
) -> None:
    clock = AuthorityClock()
    seeded = await seed_team(database, clock)
    accounts = GraphAccounts()
    async with database.transaction() as writer:
        seed = Seeder(writer)
        version_id = await seed.graph_version(seeded.graph_id)
    async with admin_app(database, api_capture, client, clock, preparer) as (
        browser,
        transport,
    ):
        admin = await issue_token(browser, transport, signer, SUBJECT)
        admin_h = {"authorization": "Bearer " + admin.token}
        path = f"/api/v1/namespaces/{NAMESPACE}/graphs/{GRAPH}/account"

        initial = await browser.get(path, headers=admin_h)
        missing = await browser.get(
            f"/api/v1/namespaces/{NAMESPACE}/graphs/absent/account", headers=admin_h
        )
        enabled = await browser.put(path, headers=admin_h, json={"enabled": True})
        async with database.transaction() as writer:
            values = Seeder(writer).run_values(
                seeded.namespace_id, seeded.graph_id, version_id
            )
            run_id = str(values["id"])
            await accounts.insert_run(writer, values)
        disabled = await browser.put(path, headers=admin_h, json={"enabled": False})
        shown = await browser.get(path, headers=admin_h)
        async with database.transaction() as writer:
            is_superseded = await accounts.superseded(
                writer, seeded.namespace_id, seeded.graph_id, run_id
            )
            audit_kinds = (
                (
                    await writer.execute(
                        select(event.c.kind)
                        .where(event.c.namespace_id == seeded.namespace_id)
                        .order_by(event.c.id)
                    )
                )
                .scalars()
                .all()
            )

    assert initial.status_code == 200
    assert initial.headers["cache-control"] == "no-store"
    assert initial.json() == {
        "graph": GRAPH,
        "configured": False,
        "enabled": None,
        "revision": None,
    }
    assert missing.status_code == 404
    assert enabled.status_code == 200
    assert enabled.json() == {
        "graph": GRAPH,
        "configured": True,
        "enabled": True,
        "revision": 1,
    }
    assert disabled.status_code == 200
    assert disabled.json() == {
        "graph": GRAPH,
        "configured": True,
        "enabled": False,
        "revision": 2,
    }
    assert shown.json() == disabled.json()
    assert is_superseded is True
    assert list(audit_kinds) == ["graph_account.updated", "graph_account.updated"]


@pytest.mark.parametrize(
    ("arguments", "exit_code", "message", "details"),
    [
        (["tokens", "revoke", "invalid-token"], 2, "invalid admin arguments", {}),
        (
            ["members", "list", "--namespace", "../bad"],
            78,
            "invalid client configuration: --namespace: invalid",
            {"field_path": "--namespace", "rule": "invalid"},
        ),
    ],
)
@pytest.mark.asyncio
async def test_admin_cli_refuses_bad_input_before_requesting_credentials(
    arguments: list[str], exit_code: int, message: str, details: dict[str, str]
) -> None:
    environment: dict[str, str] = {}

    result = await kora(["admin", *arguments, "--json"], environment)

    assert result.code == exit_code
    assert json.loads(result.stdout) == {
        "error": {
            "origin": "client",
            "code": "API003",
            "message": message,
            "location": None,
            "retryable": False,
            "details": details,
            "request_id": None,
        }
    }
    assert result.stderr == b""
    assert arguments[-1].encode() not in result.stdout + result.stderr


@pytest.mark.asyncio
async def test_admin_cli_and_mcp_parity_over_https(
    database: Database,
    api_capture: Capture,
    client: OidcClient,
    signer: RSAPrivateKey,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    clock = AuthorityClock()
    seeded = await seed_team(database, clock)
    responses: list[httpx.Response] = []
    transport = AsyncClient(
        transport=httpx.MockTransport(lambda _request: responses.pop(0)),
        trust_env=False,
    )
    tls = write_tls_material(tmp_path)
    trust = ssl.create_default_context(cafile=str(tls.authority))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"https://127.0.0.1:{listener.getsockname()[1]}"
        team = team_routes(
            origin,
            ConsoleAssets(b"doc", {}),
            database,
            clock,
            replace(client, redirect_uri=origin + CALLBACK),
            transport,
        )
        routes = TeamAdminRoutes(
            database,
            clock,
            IdentifierGenerator(clock.now),
            parse_instance_admins(INSTANCE_ADMIN_RAW),
        )
        app = create_application(
            team.authenticator,
            api_capture.diagnostics,
            clock,
            RequestIds(),
            deployment_services(database, preparer, HARNESS),
            team=team,
            team_admin=routes,
        )
        async with (
            transport,
            serve(app, listener, tls),
            AsyncClient(
                base_url=origin,
                trust_env=False,
                verify=trust,
                headers={"Connection": "close"},
            ) as browser,
        ):
            cli_tok = await issue_token(browser, responses, signer, SUBJECT, "cli")
            mcp_tok = await issue_token(browser, responses, signer, SUBJECT, "mcp")
            common = {"KORA_URL": origin, "KORA_CA_BUNDLE": str(tls.authority)}
            env = common | {"KORA_NAMESPACE": NAMESPACE, "KORA_TOKEN": cli_tok.token}
            session = await start(
                common | {"KORA_MCP_TOKEN": mcp_tok.token}, "operating"
            )

            async def call_mcp(name: str, arguments: JsonObject) -> JsonObject:
                response = await session.request(
                    "tools/call", {"name": name, "arguments": arguments}
                )
                return child(response, "result", "structuredContent")

            try:
                cli_members = await kora(["admin", "members", "list", "--json"], env)
                mcp_members = await call_mcp(
                    "kora_admin_members",
                    {"action": "list", "namespace": NAMESPACE},
                )
                cli_acct_show = await kora(
                    ["admin", "account", "show", GRAPH, "--json"], env
                )
                mcp_acct_show = await call_mcp(
                    "kora_admin_account",
                    {"action": "show", "namespace": NAMESPACE, "graph": GRAPH},
                )
                cli_acct_set = await kora(
                    ["admin", "account", "set", GRAPH, "--enabled", "--json"], env
                )
                mcp_acct_set = await call_mcp(
                    "kora_admin_account",
                    {
                        "action": "set",
                        "namespace": NAMESPACE,
                        "graph": GRAPH,
                        "enabled": False,
                    },
                )
                cli_id_create = await kora(
                    [
                        "admin",
                        "identities",
                        "create",
                        "--issuer",
                        ISSUER,
                        "--subject",
                        "cli-new-sub",
                        "--json",
                    ],
                    env,
                )
                mcp_id_create = await call_mcp(
                    "kora_admin_identities",
                    {
                        "action": "create",
                        "issuer": ISSUER,
                        "subject": "mcp-new-sub",
                        "enabled": True,
                    },
                )
                mcp_owner = cast("str", mcp_id_create["owner_id"])
                cli_id_set = await kora(
                    [
                        "admin",
                        "identities",
                        "set",
                        mcp_owner,
                        "--disabled",
                        "--json",
                    ],
                    env,
                )
                mcp_id_set = await call_mcp(
                    "kora_admin_identities",
                    {"action": "set", "owner_id": mcp_owner, "enabled": True},
                )
                cli_member_set = await kora(
                    [
                        "admin",
                        "members",
                        "set",
                        seeded.viewer_owner,
                        "--viewer",
                        "--operator",
                        "--json",
                    ],
                    env,
                )
                mcp_member_remove = await call_mcp(
                    "kora_admin_members",
                    {
                        "action": "remove",
                        "namespace": NAMESPACE,
                        "owner_id": seeded.viewer_owner,
                    },
                )
                cli_tok_revoke = await kora(
                    [
                        "admin",
                        "tokens",
                        "revoke",
                        IdentifierGenerator(clock.now).new(),
                        "--json",
                    ],
                    env,
                )
                mcp_tok_revoke = await call_mcp(
                    "kora_admin_tokens",
                    {
                        "action": "revoke",
                        "token_id": IdentifierGenerator(clock.now).new(),
                    },
                )
            finally:
                status, stderr = await session.close()

    assert status == 0
    assert cli_members.code == 0
    assert json.loads(cli_members.stdout) == mcp_members
    assert cli_acct_show.code == 0
    assert json.loads(cli_acct_show.stdout) == mcp_acct_show
    assert cli_acct_set.code == 0
    assert json.loads(cli_acct_set.stdout)["revision"] == 1
    assert mcp_acct_set["revision"] == 2
    assert cli_id_create.code == 0
    assert set(json.loads(cli_id_create.stdout)) == {"owner_id", "enabled"}
    assert set(mcp_id_create) == {"owner_id", "enabled"}
    assert cli_id_set.code == 0
    assert json.loads(cli_id_set.stdout) == {"owner_id": mcp_owner, "enabled": False}
    assert mcp_id_set == {"owner_id": mcp_owner, "enabled": True}
    assert cli_member_set.code == 0
    assert json.loads(cli_member_set.stdout)["operator"] is True
    assert mcp_member_remove == {
        "namespace": NAMESPACE,
        "owner_id": seeded.viewer_owner,
        "removed": True,
    }
    assert cli_tok_revoke.code == 0
    assert json.loads(cli_tok_revoke.stdout) == {"revoked": True}
    assert mcp_tok_revoke == {"revoked": True}
    for secret in ("cli-new-sub", "mcp-new-sub", cli_tok.token, mcp_tok.token):
        assert secret.encode() not in stderr
        assert secret not in cli_members.stdout.decode()


@pytest.mark.asyncio
async def test_disabled_admin_does_not_satisfy_last_admin_guard(
    database: Database,
    api_capture: Capture,
    client: OidcClient,
    signer: RSAPrivateKey,
    preparer: DeploymentPreparer,
) -> None:
    clock = AuthorityClock()
    seeded = await seed_team(database, clock)
    async with database.transaction() as writer:
        await writer.execute(
            team_identity.update()
            .where(team_identity.c.id == seeded.viewer_owner)
            .values(enabled=False)
        )
        await writer.execute(
            team_membership.update()
            .where(
                team_membership.c.owner_id == seeded.viewer_owner,
                team_membership.c.namespace_id == seeded.namespace_id,
            )
            .values(admin=True)
        )
    async with admin_app(
        database, api_capture, client, clock, preparer, allowlist_raw=None
    ) as (browser, transport):
        admin = await issue_token(browser, transport, signer, SUBJECT)
        admin_h = {"authorization": "Bearer " + admin.token}

        remove_last = await browser.delete(
            f"/api/v1/namespaces/{NAMESPACE}/memberships/{seeded.admin_owner}",
            headers=admin_h,
        )
        empty_allowlist = await browser.post(
            "/api/v1/admin/identities",
            headers=admin_h,
            json={"issuer": ISSUER, "subject": "blocked-sub"},
        )
        bad_query = await browser.get(
            f"/api/v1/namespaces/{NAMESPACE}/memberships?extra=1",
            headers=admin_h,
        )
        bad_owner = await browser.delete(
            f"/api/v1/namespaces/{NAMESPACE}/memberships/not-a-ulid",
            headers=admin_h,
        )

    assert remove_last.status_code == 409
    assert remove_last.headers["cache-control"] == "no-store"
    assert empty_allowlist.status_code == 403
    assert empty_allowlist.headers["cache-control"] == "no-store"
    assert bad_query.status_code == 422
    assert bad_query.headers["cache-control"] == "no-store"
    assert bad_owner.status_code == 422
    assert bad_owner.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_zero_membership_instance_admin_and_auth_before_validation(
    database: Database,
    api_capture: Capture,
    client: OidcClient,
    signer: RSAPrivateKey,
    preparer: DeploymentPreparer,
) -> None:
    clock = AuthorityClock()
    seeded = await seed_team(database, clock)
    break_glass_sub = "break-glass-sub"
    async with database.transaction() as writer:
        break_glass_id = Seeder(writer).new_id()
        await writer.execute(
            insert(team_identity).values(
                id=break_glass_id,
                issuer=ISSUER,
                subject=break_glass_sub,
                enabled=True,
                created_at=clock.now(),
                updated_at=clock.now(),
            )
        )
    allowlist = json.dumps([{"issuer": ISSUER, "subject": break_glass_sub}])
    async with admin_app(
        database, api_capture, client, clock, preparer, allowlist_raw=allowlist
    ) as (browser, transport):
        bg = await issue_token(browser, transport, signer, break_glass_sub)
        viewer = await issue_token(browser, transport, signer, "viewer-sub")
        bg_h = {"authorization": "Bearer " + bg.token}
        viewer_h = {"authorization": "Bearer " + viewer.token}
        missing_token = IdentifierGenerator(clock.now).new()

        ns_denied = await browser.get(
            f"/api/v1/namespaces/{NAMESPACE}/memberships", headers=bg_h
        )
        created = await browser.post(
            "/api/v1/admin/identities",
            headers=bg_h,
            json={"issuer": ISSUER, "subject": "created-by-bg"},
        )
        updated = await browser.patch(
            f"/api/v1/admin/identities/{seeded.viewer_owner}",
            headers=bg_h,
            json={"enabled": True},
        )
        revoked = await browser.delete(
            f"/api/v1/admin/tokens/{missing_token}", headers=bg_h
        )
        unpriv_bad_body = await browser.post(
            "/api/v1/admin/identities",
            headers=viewer_h | {"content-type": "application/json"},
            content=b"{bad",
        )
        bg_bad_body = await browser.post(
            "/api/v1/admin/identities",
            headers=bg_h | {"content-type": "application/json"},
            content=b"{bad",
        )
    diagnostics = json.dumps(api_capture.finish())

    assert ns_denied.status_code == 403
    assert created.status_code == 201
    assert updated.status_code == 200
    assert revoked.status_code == 204
    assert unpriv_bad_body.status_code == 403
    assert bg_bad_body.status_code == 422
    assert "validation_error" in diagnostics
    assert break_glass_sub not in diagnostics
    assert "created-by-bg" not in diagnostics


@pytest.mark.parametrize("bad_id", ["abc", "01arminvalid00000000000000", "0" * 27])
def test_team_admin_models_require_ulid_ids(bad_id: str) -> None:
    member_error: ValidationError | None = None
    identity_error: ValidationError | None = None
    members_cmd_error: ValidationError | None = None
    identities_cmd_error: ValidationError | None = None
    tokens_cmd_error: ValidationError | None = None

    try:
        MemberRecord(
            owner_id=bad_id,
            enabled=True,
            viewer=True,
            operator=False,
            editor=False,
            admin=False,
            transcripts=False,
            approve=False,
        )
    except ValidationError as caught:
        member_error = caught
    try:
        IdentityRecord(owner_id=bad_id, enabled=True)
    except ValidationError as caught:
        identity_error = caught
    try:
        AdminMembersCommand(action="remove", namespace=NAMESPACE, owner_id=bad_id)
    except ValidationError as caught:
        members_cmd_error = caught
    try:
        AdminIdentitiesCommand(action="set", owner_id=bad_id, enabled=False)
    except ValidationError as caught:
        identities_cmd_error = caught
    try:
        AdminTokensCommand(action="revoke", token_id=bad_id)
    except ValidationError as caught:
        tokens_cmd_error = caught

    assert member_error is not None
    assert identity_error is not None
    assert members_cmd_error is not None
    assert identities_cmd_error is not None
    assert tokens_cmd_error is not None
