import asyncio
import json
import socket
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from typing import Literal

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event as sql_event
from sqlalchemy import insert, select, update
from sqlalchemy.util import await_

from kora.__main__ import serving_deployment_preparer
from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import CSRF, SESSION
from kora.api.exchange import COMPONENT, ApiExchange
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.graph_protection import (
    DeactivateGraph,
    ProtectGraph,
    ProtectionRejected,
    ProtectionSettings,
    configure_protection,
)
from kora.api.graph_services import GraphServices
from kora.api.team_routes import TeamRoutes
from kora.client import KoraClient
from kora.client.documents import read_graph_deployment
from kora.conformance.authentication import authentication_context
from kora.conformance.capture import Capture, captured
from kora.db.attempt_capacity import read_graph_cap_source
from kora.db.connection import (
    Database,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
    DatabaseWriterFailure,
    DatabaseWriterRejected,
    Dialect,
)
from kora.db.graph_defaults import clear_graph_default, save_graph_default
from kora.db.protection import GraphProtected
from kora.db.tables import (
    event,
    graph_default,
    graph_protection,
    graph_version,
    release_candidate,
    run,
)
from kora.db.team_authentication import TeamDirectory
from kora.engine.graph_accounts import GraphAccounts
from kora.engine.team_execution import TeamExecution
from kora.engine.worker_registration import Registration, register_worker
from kora.graph import CompiledGraph, compile_graph
from kora.ir.json import JsonObject
from kora.models.candidates import Candidate, CandidateStatus
from kora.models.team_admin import IdentityAllowlistEntry
from kora.observability import Level, LoggingSettings
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.standalone.team_authentication import team_routes
from kora.standalone.team_server import (
    TeamServerConfigError,
    TeamServerController,
    TeamWorkerBindingSettings,
    open_team_server,
    read_team_server_settings,
    verify_team_database,
)
from tests.api.deployment_cases import preparer
from tests.api.scheduler_claim_support import service_identity
from tests.api.support import RequestIds, api_capture, deployment_services, storage_dir
from tests.api.test_console_sessions import SAME_ORIGIN
from tests.api.worker_support import registration
from tests.cli.process import kora
from tests.client.support import write_tls_material
from tests.db.seed import Seeder
from tests.engine.graph_output_cases import child
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.team import membership
from tests.plugins.authentication.test_oidc import ISSUER, client, signer
from tests.team_authorization.test_git_release import EXAMPLES, GRAPH, operate, tools
from tests.team_authorization.test_team_browser import CALLBACK, mutation, person
from tests.team_authorization.test_team_clients import serve

__all__ = ["api_capture", "client", "preparer", "signer", "storage_dir"]
BASE = "/api/v1/namespaces/default"
PATH = f"{BASE}/graphs/{GRAPH}"
STAGE = PATH + "/candidates"
SOURCE = (EXAMPLES / "support-topic/graph.py").read_text()


def document(root: Path, text: str) -> JsonObject:
    source = root / "graph.py"
    source.write_text(text)
    compiled = compile_graph(source)
    assert isinstance(compiled, CompiledGraph)
    return {"graph": GRAPH, "ir": compiled.document, "resources": []}


def headers(token: str) -> dict[str, str]:
    return {"Authorization": "Bearer " + token}


@dataclass(repr=False)
class Stand:
    origin: str
    listener: socket.socket
    team: TeamRoutes
    services: GraphServices
    capture: Capture
    clock: AuthorityClock
    settings: ProtectGraph
    author: str
    editor: str
    reviewer: str
    viewer: str
    mcp: str
    candidate: JsonObject
    old: str
    source: str

    async def configure(self, settings: ProtectionSettings) -> None:
        await configure_protection(
            self.services, self.clock, "default", self.settings.namespace_id, settings
        )

    def app(self, settings: ProtectionSettings | None) -> ApiExchange:
        return create_application(
            self.team.authenticator,
            self.capture.diagnostics,
            self.clock,
            RequestIds(),
            self.services,
            team=self.team,
            protection=settings,
        )

    def http(self, settings: ProtectionSettings | None) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app(settings)),
            base_url=self.origin,
            trust_env=False,
        )


@pytest_asyncio.fixture
async def stand(
    team_harness: Literal["codex", "pi", "claude"],
    database: Database,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    tmp_path: Path,
) -> AsyncGenerator[Stand]:
    author = await person(database, directory, "author")
    reviewer = await person(database, directory, "reviewer")
    viewer = await person(database, directory, "viewer")
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        for owner, grant in (
            (
                author,
                membership(
                    namespace, editor=True, viewer=True, transcripts=True, admin=True
                ),
            ),
            (
                reviewer,
                membership(namespace, editor=True, viewer=True, transcripts=True),
            ),
            (viewer, membership(namespace, viewer=True, operator=True)),
        ):
            await writer.execute(
                insert(directory.membership).values(
                    owner_id=owner, **grant.model_dump(), **seed.stamps()
                )
            )
    clock = AuthorityClock()
    ctx = replace(authentication_context(api_capture), clock=clock)
    source = SOURCE.replace("Harness.CODEX", f"Harness.{team_harness.upper()}")
    original = deployment_services(database, preparer, team_harness)
    if team_harness == "claude":
        identity = await service_identity(database, namespace)
        worker = registration(identity)
        async with database.transaction() as writer:
            await register_worker(
                writer,
                Registration(
                    worker.name,
                    worker.incarnation_id,
                    worker.runtime,
                    worker.execution_domain_id,
                    worker.version,
                    worker.capacity,
                    worker.process,
                ),
                identity.principal,
                portable=False,
                now=clock.now(),
                event_id=Seeder(writer).new_id(),
            )
        controller = TeamServerController(
            database,
            namespace,
            TeamWorkerBindingSettings(
                worker.name,
                worker.incarnation_id,
                worker.execution_domain_id,
                harness=team_harness,
            ),
            clock,
        )
        controller.activate()
        execution = replace(controller.execution(), local_team=True)
    else:
        execution = TeamExecution(
            team_harness, "local", "worker", "incarnation", "domain", lambda: True
        )
    services = replace(
        original,
        selection=replace(
            original.selection, team_agent=True, local_team=execution.local_team
        ),
        team_execution=execution,
    )
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"https://127.0.0.1:{listener.getsockname()[1]}"
        async with httpx.AsyncClient(trust_env=False) as transport:
            team = team_routes(
                origin,
                ConsoleAssets(b"doc", {}),
                database,
                clock,
                replace(client, redirect_uri=origin + CALLBACK),
                transport,
            )
            editor = (await team.issue(author, "cli", ctx)).token
            colleague = (await team.issue(reviewer, "cli", ctx)).token
            reader = (await team.issue(viewer, "cli", ctx)).token
            mcp = (await team.issue(author, "mcp", ctx)).token
            app = create_application(
                team.authenticator,
                api_capture.diagnostics,
                clock,
                RequestIds(),
                services,
                team=team,
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=origin,
                headers=headers(editor),
            ) as http:
                a = await http.post(PATH + "/versions", json=document(tmp_path, source))
                old = await http.post(
                    PATH + "/versions",
                    json=document(tmp_path, source.replace("Return", "Always return")),
                )
                assert a.status_code == old.status_code == 201
                first = a.json()["graph_version_id"]
                second = old.json()["graph_version_id"]
                selected = await http.put(
                    PATH + "/default-version",
                    json={"graph_version": first, "expected_graph_version": second},
                )
                assert selected.status_code == 200
                unprotected = CandidateStatus.model_validate(
                    (await http.get(STAGE)).json()
                )
                assert unprotected.mode == "unprotected"
            graph_id = unprotected.graph_id
            async with database.transaction() as writer:
                await GraphAccounts().set_enabled(
                    writer, namespace, graph_id, True, clock.now()
                )
            settings = ProtectGraph(
                action="protect",
                namespace_id=namespace,
                graph_id=graph_id,
                expected_revision=0,
                expected_graph_version=first,
                suite_digest="a" * 64,
                rules_digest="b" * 64,
                decision_makers=(
                    IdentityAllowlistEntry(issuer=ISSUER, subject="reviewer"),
                ),
            )
            candidate = document(
                tmp_path,
                source.replace("Return", "Double charges mean billing. Return"),
            )
            instance = Stand(
                origin,
                listener,
                team,
                services,
                api_capture,
                clock,
                settings,
                author,
                editor,
                colleague,
                reader,
                mcp,
                candidate | {"expected_revision": 1},
                second,
                source,
            )
            yield instance
            team.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex", "pi", "claude"])
async def test_isolated_prompt_registration_preserves_every_released_identity(
    stand: Stand, database: Database, tmp_path: Path
) -> None:
    settings = stand.settings
    async with database.read_snapshot() as reader:
        versions = (
            await reader.execute(select(graph_version).order_by(graph_version.c.number))
        ).all()
        pin = (await reader.execute(select(graph_default))).one()
        capacity = await read_graph_cap_source(reader, settings.graph_id)
    await stand.configure(settings)

    async with stand.http(settings) as http:
        accepted = await http.post(
            STAGE, headers=headers(stand.editor), json=stand.candidate
        )
        assert accepted.status_code == 200, accepted.text
        receipt = Candidate.model_validate(accepted.json())
        repeated = await http.post(
            STAGE, headers=headers(stand.reviewer), json=stand.candidate
        )
        reused = await http.post(
            PATH + "/versions",
            headers=headers(stand.editor),
            json=document(tmp_path, stand.source),
        )
        previous = document(tmp_path, stand.source.replace("Return", "Always return"))
        rejected = await http.post(
            PATH + "/versions", headers=headers(stand.editor), json=previous
        )
        alias = await http.post(
            STAGE,
            headers=headers(stand.editor),
            json=previous | {"expected_revision": 1},
        )
        renamed = document(
            tmp_path,
            stand.source.replace("Return", "Double charges mean billing. Return")
            + "\n",
        )
        changed_source = await http.post(
            STAGE,
            headers=headers(stand.editor),
            json=renamed | {"expected_revision": 1},
        )
        status = await http.get(STAGE, headers=headers(stand.viewer))
        editor = await http.get(STAGE, headers=headers(stand.editor))
        reviewer = await http.get(STAGE, headers=headers(stand.reviewer))
        forbidden = await http.post(
            STAGE, headers=headers(stand.viewer), json=stand.candidate
        )
        changed = await http.post(
            PATH + "/versions",
            headers=headers(stand.editor),
            json=document(
                tmp_path, stand.source.replace("Return", "Different. Return")
            ),
        )
        switch = await http.put(
            PATH + "/default-version",
            headers=headers(stand.editor),
            json={
                "graph_version": stand.old,
                "expected_graph_version": settings.expected_graph_version,
            },
        )
        catalog = await http.get(
            BASE + "/launchable-graphs", headers=headers(stand.viewer)
        )
        fake = "gv_" + receipt.candidate_id[3:]
        hidden = await http.get(
            BASE + "/launchable-graphs/" + GRAPH,
            params={"graph_version": fake},
            headers=headers(stand.viewer),
        )
        schedules = [
            await http.put(
                PATH + "/triggers/weekly",
                json={
                    "graph_version": version,
                    "params": {"message": "Synthetic"},
                    "day": "fri",
                    "time": "09:00",
                    "timezone": "Europe/Moscow",
                },
                headers=headers(stand.viewer),
            )
            for version in (settings.expected_graph_version, fake, receipt.candidate_id)
        ]
        weekly = await http.get(PATH + "/triggers", headers=headers(stand.viewer))
        starts = [
            await http.post(
                PATH + "/runs",
                json={"params": {"message": "Synthetic"}, **selection},
                headers=headers(stand.viewer),
            )
            for selection in (
                {"graph_version": fake},
                {"graph_version": receipt.candidate_id},
                {},
                {"graph_version": stand.old},
            )
        ]
    async with database.read_snapshot() as reader:
        after = (
            await reader.execute(select(graph_version).order_by(graph_version.c.number))
        ).all()
        current = (await reader.execute(select(graph_default))).one()
        limit = await read_graph_cap_source(reader, settings.graph_id)
        staged = (await reader.execute(select(release_candidate))).one()
        runs = (await reader.execute(select(run.c.graph_version_id))).scalars().all()

    assert reused.json()["graph_version_id"] == settings.expected_graph_version
    assert rejected.status_code == 403
    assert alias.status_code == changed_source.status_code == 409
    assert receipt.author_id == stand.author
    assert receipt.number == 1
    assert repeated.json() == accepted.json() == status.json()["candidates"][0]
    assert status.headers["cache-control"] == "no-store"
    assert "Double charges" not in status.text
    assert not status.json()["can_stage"]
    assert editor.json()["can_stage"]
    assert reviewer.json()["decision_maker"]
    assert not editor.json()["decision_maker"]
    assert forbidden.status_code == changed.status_code == switch.status_code == 403
    assert catalog.json()["items"] == [
        {
            "graph": GRAPH,
            "graph_version_id": settings.expected_graph_version,
            "number": 1,
        }
    ]
    assert hidden.status_code == 404
    assert [response.status_code for response in schedules] == [200, 404, 422]
    assert weekly.json() == schedules[0].json()
    assert [response.status_code for response in starts[:2]] == [404, 422]
    assert [response.json()["graph_version_id"] for response in starts[2:]] == [
        settings.expected_graph_version,
        stand.old,
    ]
    assert sorted(runs) == sorted([stand.old[3:], settings.expected_graph_version[3:]])
    assert after == versions
    assert current == pin
    assert capacity == limit
    assert staged.id == receipt.candidate_id[3:]
    assert "Double charges" in staged.ir


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex", "pi", "claude"])
async def test_protection_survives_restart_and_requires_an_explicit_cas_to_unlock(
    stand: Stand,
    database: Database,
    client: OidcClient,
    tmp_path: Path,
    storage_dir: Path,
) -> None:
    tls = write_tls_material(tmp_path)
    config = stand.settings
    environment = {
        "KORA_DATABASE_URL": database.settings.url.render_as_string(
            hide_password=False
        ),
        "KORA_TEAM_STORAGE_DIR": str(storage_dir / "store"),
        "KORA_TEAM_HTTPS_ORIGIN": stand.origin,
        "KORA_TEAM_TLS_CERT_FILE": str(tls.certificate),
        "KORA_TEAM_TLS_KEY_FILE": str(tls.key),
    }
    if stand.services.selection.harness != "codex":
        environment["KORA_TEAM_WORKER_HARNESS"] = stand.services.selection.harness
    editor = headers(stand.editor)
    key = "KORA_TEAM_GRAPH_PROTECTION"
    changed = document(tmp_path, stand.source.replace("Return", "Changed. Return"))
    disable = DeactivateGraph(
        action="deactivate",
        namespace_id=config.namespace_id,
        graph_id=config.graph_id,
        expected_revision=1,
    )

    def reject_registration(
        connection: object, cursor: object, statement: str, *args: object
    ) -> None:
        if "INSERT INTO graph_protection" in statement:
            raise DatabaseWriterRejected(DatabaseWriterFailure.UNAVAILABLE)

    def factory(db: Database, transport: httpx.AsyncClient) -> TeamRoutes:
        if reject_writer:
            sql_event.listen(
                db.writer_engine.sync_engine,
                "before_cursor_execute",
                reject_registration,
            )
        return team_routes(
            stand.origin,
            ConsoleAssets(b"doc", {}),
            db,
            stand.clock,
            replace(client, redirect_uri=stand.origin + CALLBACK),
            transport,
        )

    @asynccontextmanager
    async def restart(
        command: ProtectionSettings | None,
        *,
        harness: str | None = None,
    ) -> AsyncGenerator[httpx.AsyncClient]:
        env = (
            environment
            if command is None
            else environment | {key: command.model_dump_json()}
        )
        if harness is not None:
            env = env | {"KORA_TEAM_WORKER_HARNESS": harness}
        settings = read_team_server_settings(env, port=stand.listener.getsockname()[1])
        async with open_team_server(
            settings,
            stand.clock,
            stand.capture.diagnostics,
            serving_deployment_preparer(stand.clock),
            team_factory=factory,
        ) as (apps, _):
            assert apps.scheduler is None
            assert apps.controller is None
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=apps.primary),
                base_url=stand.origin,
                headers=editor,
            ) as http:
                yield http

    for raw in (
        "",
        "[]",
        "{" * 20000,
        config.model_dump_json()[:-1] + ',"action":"deactivate"}',
    ):
        with pytest.raises(TeamServerConfigError, match="invalid_graph_protection"):
            read_team_server_settings(environment | {key: raw})
    reject_writer = True
    with pytest.raises(TeamServerConfigError, match="graph_protection_refused"):
        async with restart(config):
            pytest.fail("a rejected writer was accepted")
    reject_writer = False
    async with restart(config) as initial:
        receipt = await initial.post(STAGE, json=stand.candidate)
    alternate = "pi" if stand.services.selection.harness == "codex" else "codex"
    with pytest.raises(TeamServerConfigError, match="graph_protection_refused"):
        async with restart(config, harness=alternate):
            pytest.fail("another harness reused protection")
    async with restart(config) as reopened:
        same = await reopened.post(STAGE, json=stand.candidate)
    with pytest.raises(TeamServerConfigError, match="graph_protection_refused"):
        async with restart(config.model_copy(update={"rules_digest": "c" * 64})):
            pytest.fail("stale settings were accepted")
    async with restart(None) as missing:
        locked = await missing.get(STAGE)
        denied = await missing.post(STAGE, json=stand.candidate)
        bypass = await missing.post(PATH + "/versions", json=changed)
        switch = await missing.put(
            PATH + "/default-version",
            json={
                "graph_version": stand.old,
                "expected_graph_version": config.expected_graph_version,
            },
        )
    async with database.transaction() as writer:
        with pytest.raises(GraphProtected):
            await clear_graph_default(writer, config.graph_id)
        with pytest.raises(GraphProtected):
            await save_graph_default(writer, config.graph_id, 2, stand.clock.now())
    async with restart(disable) as unlocked:
        unprotected = await unlocked.get(STAGE)
        published = await unlocked.post(PATH + "/versions", json=changed)
    async with restart(disable) as repeated:
        current = await repeated.get(STAGE)
    with pytest.raises(ProtectionRejected):
        await stand.configure(config)
    async with database.read_snapshot() as reader:
        history = (
            await reader.execute(
                select(
                    graph_protection.c.revision, graph_protection.c.enabled
                ).order_by(graph_protection.c.revision)
            )
        ).all()
        audit = (
            await reader.execute(
                select(event.c.actor, event.c.payload).where(
                    event.c.kind == "graph.unprotected"
                )
            )
        ).one()

    assert receipt.status_code == 200
    assert receipt.json() == same.json()
    assert locked.json()["mode"] == "locked"
    assert locked.json()["candidates"] == [receipt.json()]
    assert (denied.status_code, bypass.status_code, switch.status_code) == (
        409,
        403,
        403,
    )
    assert unprotected.json()["mode"] == "unprotected"
    assert unprotected.json()["revision"] == 2
    assert published.status_code == 201
    assert current.json()["default_version"] == published.json()["graph_version_id"]
    assert history == [(1, True), (2, False)]
    assert audit.actor == {"kind": "system", "component": "installation"}
    assert audit.payload["revision"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex", "pi", "claude"])
async def test_incompatible_candidates_and_untrusted_settings_never_write(
    stand: Stand,
    database: Database,
    tmp_path: Path,
) -> None:
    config = stand.settings
    alternatives = [
        stand.source,
        stand.source.replace("message: str", "ticket: str").replace(
            "Return", "Now return"
        ),
        stand.source.replace("topic: Literal", "label: Literal").replace(
            "Return", "Now return"
        ),
        stand.source.replace('"classify"', '"choose"').replace("Return", "Now return"),
    ]
    editor = headers(stand.editor)
    async with stand.http(config) as http:
        with pytest.raises(ProtectionRejected):
            await stand.configure(
                config.model_copy(update={"expected_graph_version": stand.old})
            )
        await stand.configure(config)
        refused = [
            await http.post(
                STAGE,
                json=document(tmp_path, source) | {"expected_revision": 1},
                headers=editor,
            )
            for source in alternatives
        ]
        untrusted = [
            await http.post(STAGE, json=stand.candidate | extra, headers=editor)
            for extra in (
                {"author_id": stand.author},
                {"rules_digest": "a" * 64},
                {"expected_revision": True},
                {"resources": [{"unsupported": True}]},
            )
        ]
        wrong = await http.post(
            STAGE, headers=editor, json=stand.candidate | {"expected_revision": 2}
        )
        duplicate = await http.post(
            STAGE,
            headers=editor | {"content-type": "application/json"},
            content=json.dumps(stand.candidate)[:-1] + ',"expected_revision":1}',
        )
        huge = await http.post(
            STAGE,
            headers=editor | {"content-type": "application/json"},
            content=b"x" * 131073,
        )
        query = await http.get(STAGE + "?author=other", headers=editor)
        async with database.transaction() as writer:
            await GraphAccounts().set_enabled(
                writer, config.namespace_id, config.graph_id, False, stand.clock.now()
            )
        revoked = await http.post(STAGE, headers=editor, json=stand.candidate)
        locked = await http.get(STAGE, headers=editor)
    async with database.read_snapshot() as reader:
        rows = (await reader.execute(select(release_candidate))).all()

    assert all(
        response.status_code == 422
        for response in (*refused, *untrusted, duplicate, huge, query)
    )
    assert wrong.status_code == revoked.status_code == 409
    assert locked.json()["mode"] == "locked"
    assert not locked.json()["can_stage"]
    assert not rows


@pytest.mark.asyncio
async def test_console_requires_same_origin_live_editor_and_csrf(
    stand: Stand, database: Database, directory: TeamDirectory
) -> None:
    settings = stand.settings
    await stand.configure(settings)
    session = stand.team.console.sessions.start_team(stand.author)
    assert session is not None
    path = "/console" + STAGE

    async with stand.http(settings) as browser:
        browser.cookies.set(SESSION, session[0])
        browser.cookies.set(CSRF, session[1].csrf)
        no_origin = await browser.get(path)
        bearer = await browser.get(path, headers=SAME_ORIGIN | headers(stand.editor))
        no_csrf = await browser.post(path, headers=SAME_ORIGIN, json=stand.candidate)
        first = await browser.post(
            path, headers=mutation(browser), json=stand.candidate
        )
        status = await browser.get(path, headers=SAME_ORIGIN)
        async with database.transaction() as writer:
            await writer.execute(
                update(directory.membership)
                .where(directory.membership.c.owner_id == stand.author)
                .values(editor=False)
            )
        revoked = await browser.post(
            path, headers=mutation(browser), json=stand.candidate
        )
        stand.team.console.sessions.sessions.clear()
        expired = await browser.get(path, headers=SAME_ORIGIN)

    assert no_origin.status_code == bearer.status_code == no_csrf.status_code == 403
    assert first.status_code == 200
    assert status.json()["candidates"] == [first.json()]
    assert revoked.status_code == 403
    assert expired.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex", "pi", "claude"])
async def test_cli_python_and_mcp_share_the_trial_receipt(
    stand: Stand, tmp_path: Path
) -> None:
    await stand.configure(stand.settings)
    tls = write_tls_material(tmp_path)
    env = {
        "KORA_URL": stand.origin,
        "KORA_NAMESPACE": "default",
        "KORA_CA_BUNDLE": str(tls.authority),
        "KORA_TOKEN": stand.editor,
        "KORA_MCP_TOKEN": stand.mcp,
    }
    path = tmp_path / "candidate.json"
    path.write_text(json.dumps(stand.candidate["ir"]))

    async with (
        serve(stand.app(stand.settings), stand.listener, tls),
        tools(env, "authoring") as authoring,
        tools(env, "operating") as operating,
        KoraClient(stand.origin, stand.editor, ca_bundle=tls.authority) as python,
    ):
        staged = await kora(
            ["stage-candidate", str(path), "--expected-revision", "1", "--json"], env
        )
        cli = await kora(["candidates", GRAPH, "--json"], env)
        repeated = await authoring.request(
            "tools/call",
            {
                "name": "kora_stage_candidate",
                "arguments": {"path": str(path), "expected_revision": 1},
            },
        )
        status = await operate(operating, "candidates")
        request = read_graph_deployment(path)
        receipt = await python.stage_candidate(
            "default", request.request, expected_revision=1
        )
        listing = await python.candidates("default", GRAPH)
        blocked = await kora(["deploy", str(path), "--json"], env)

    assert staged.code == cli.code == 0
    assert (
        json.loads(staged.stdout)
        == child(repeated, "result", "structuredContent")
        == receipt.document
    )
    assert json.loads(cli.stdout) == status == listing.document
    assert listing.response.candidates == (receipt.response,)
    assert blocked.code == 1
    assert json.loads(blocked.stdout)["error"]["code"] == "API005"


@asynccontextmanager
async def pause_before_writer(
    stand: Stand, client: OidcClient
) -> AsyncGenerator[tuple[Stand, asyncio.Event, asyncio.Event]]:
    database = Database(stand.services.database.settings)
    engine = database.writer_engine.sync_engine
    prepared, resume = asyncio.Event(), asyncio.Event()
    sqlite = database.dialect is Dialect.SQLITE
    hook = "checkout" if sqlite else "before_cursor_execute"

    def hold(*args: object) -> None:
        if not prepared.is_set() and (
            sqlite or "pg_advisory_xact_lock" in str(args[2])
        ):
            prepared.set()
            await_(resume.wait())

    async with httpx.AsyncClient(trust_env=False) as transport:
        team = team_routes(
            stand.origin,
            ConsoleAssets(b"doc", {}),
            database,
            stand.clock,
            replace(client, redirect_uri=stand.origin + CALLBACK),
            transport,
        )
        peer = replace(
            stand, services=replace(stand.services, database=database), team=team
        )
        sql_event.listen(engine, hook, hold)
        try:
            yield peer, prepared, resume
        finally:
            resume.set()
            sql_event.remove(engine, hook, hold)
            team.close()
            await database.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("deploy", [True, False])
async def test_protection_wins_after_ordinary_writer_preflight(
    stand: Stand,
    tmp_path: Path,
    client: OidcClient,
    *,
    deploy: bool,
) -> None:
    config = stand.settings
    async with (
        pause_before_writer(stand, client) as (peer, prepared, release),
        peer.http(None) as http,
        asyncio.timeout(15),
    ):
        if deploy:
            request = http.post(
                PATH + "/versions",
                json=document(tmp_path, SOURCE.replace("Return", "Race. Return")),
                headers=headers(stand.editor),
            )
        else:
            request = http.put(
                PATH + "/default-version",
                json={
                    "graph_version": stand.old,
                    "expected_graph_version": config.expected_graph_version,
                },
                headers=headers(stand.editor),
            )

        async with asyncio.TaskGroup() as group:
            pending = group.create_task(request)
            await prepared.wait()
            await stand.configure(config)
            release.set()
        observed = await http.get(STAGE, headers=headers(stand.viewer))

    assert pending.result().status_code == 403
    assert observed.json()["default_version"] == config.expected_graph_version
    assert observed.json()["mode"] == "locked"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("intervening", "expected_code"),
    [("replay", 200), ("revoke", 403), ("token", 403), ("revision", 409)],
)
async def test_stage_checks_current_authority_and_revision_after_preparation(
    stand: Stand,
    database: Database,
    directory: TeamDirectory,
    client: OidcClient,
    intervening: str,
    expected_code: int,
) -> None:
    config = stand.settings
    await stand.configure(config)
    winner = None
    async with (
        pause_before_writer(stand, client) as (peer, prepared, resume),
        peer.http(config) as http,
        stand.http(config) as other,
        asyncio.timeout(15),
    ):
        async with asyncio.TaskGroup() as group:
            pending = group.create_task(
                http.post(STAGE, json=stand.candidate, headers=headers(stand.reviewer))
            )
            await prepared.wait()
            if intervening == "replay":
                winner = await other.post(
                    STAGE, json=stand.candidate, headers=headers(stand.editor)
                )
            elif intervening == "revision":
                await stand.configure(
                    config.model_copy(
                        update={"expected_revision": 1, "rules_digest": "f" * 64}
                    )
                )
            elif intervening == "token":
                async with database.transaction() as writer:
                    reviewer = await directory.owner(writer, ISSUER, "reviewer")
                    await writer.execute(
                        update(directory.token)
                        .where(directory.token.c.owner_id == reviewer)
                        .values(revoked_at=stand.clock.now())
                    )
            else:
                async with database.transaction() as writer:
                    await writer.execute(
                        update(directory.membership).values(editor=False)
                    )
            resume.set()
        status = await http.get(STAGE, headers=headers(stand.viewer))
    async with database.read_snapshot() as reader:
        records = (
            await reader.execute(
                select(event).where(event.c.kind == "graph.candidate_registered")
            )
        ).all()

    assert pending.result().status_code == expected_code
    assert len(records) == int(winner is not None)
    if winner is None:
        assert status.json()["candidates"] == []
    else:
        assert (
            pending.result().json() == winner.json() == status.json()["candidates"][0]
        )
        assert winner.json()["author_id"] == stand.author


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["logout", "expire", "cancel"])
async def test_authority_loss_and_cancellation_roll_back_insert_and_audit(
    stand: Stand,
    database: Database,
    interruption: str,
) -> None:
    await stand.configure(stand.settings)
    session = stand.team.console.sessions.start_team(stand.author)
    assert session is not None
    engine = database.writer_engine.sync_engine
    inserted, resume = asyncio.Event(), asyncio.Event()

    def hold(connection: object, cursor: object, statement: str, *args: object) -> None:
        if "INSERT INTO release_candidate" in statement:
            inserted.set()
            await_(resume.wait())

    async with stand.http(stand.settings) as http, asyncio.timeout(15):
        if interruption == "logout":
            http.cookies.set(SESSION, session[0])
            http.cookies.set(CSRF, session[1].csrf)
            path = "/console" + STAGE
            credentials = mutation(http)
        else:
            path = STAGE
            credentials = headers(stand.editor)
        sql_event.listen(engine, "after_cursor_execute", hold)

        try:
            async with asyncio.TaskGroup() as group:
                pending = group.create_task(
                    http.post(path, headers=credentials, json=stand.candidate)
                )
                await inserted.wait()
                if interruption == "logout":
                    stand.team.console.sessions.sessions.clear()
                elif interruption == "expire":
                    stand.clock.moment += timedelta(hours=8)
                else:
                    pending.cancel()
                resume.set()
        finally:
            resume.set()
            sql_event.remove(engine, "after_cursor_execute", hold)
    async with database.read_snapshot() as reader:
        rows = (await reader.execute(select(release_candidate))).all()
        audit = (
            await reader.execute(
                select(event).where(event.c.kind == "graph.candidate_registered")
            )
        ).all()

    if interruption == "cancel":
        assert pending.cancelled()
    elif interruption == "logout":
        assert pending.result().status_code == 401
        assert pending.result().json()["error"]["code"] == "API009"
    else:
        assert pending.result().status_code == 403
    assert not rows
    assert not audit
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_only_selected_graph_is_protected_and_roles_cannot_select_reviewers(
    stand: Stand,
    database: Database,
    directory: TeamDirectory,
    tmp_path: Path,
) -> None:
    config = stand.settings
    editor = headers(stand.editor)
    other = PATH.replace(GRAPH, "secondary")
    source = SOURCE.replace(GRAPH, "secondary")
    await stand.configure(config)

    async with stand.http(config) as http:
        releases = [
            await http.post(
                other + "/versions",
                json=document(tmp_path, text) | {"graph": "secondary"},
                headers=editor,
            )
            for text in (source, source.replace("Return", "Again. Return"))
        ]
        selection = await http.put(
            other + "/default-version",
            json={
                "graph_version": releases[0].json()["graph_version_id"],
                "expected_graph_version": releases[1].json()["graph_version_id"],
            },
            headers=editor,
        )
        current = await http.get(other + "/candidates", headers=editor)
        identity = current.json()["graph_id"]
        async with database.transaction() as writer:
            await GraphAccounts().set_enabled(
                writer, config.namespace_id, identity, True, stand.clock.now()
            )
            await writer.execute(
                update(directory.membership)
                .where(directory.membership.c.owner_id != stand.author)
                .values(transcripts=False)
            )
        with pytest.raises(ProtectionRejected):
            await stand.configure(
                config.model_copy(
                    update={
                        "graph_id": identity,
                        "expected_graph_version": current.json()["default_version"],
                    }
                )
            )
        named = await http.get(STAGE, headers=headers(stand.reviewer))
        admin = await http.get(STAGE, headers=editor)
        async with database.transaction() as writer:
            await writer.execute(
                update(directory.membership)
                .where(directory.membership.c.owner_id == stand.author)
                .values(viewer=False, transcripts=False)
            )
        staged = await http.post(STAGE, headers=editor, json=stand.candidate)
        async with database.transaction() as writer:
            await writer.execute(
                update(directory.membership)
                .where(directory.membership.c.owner_id == stand.author)
                .values(editor=False)
            )
        forbidden = await http.get(STAGE, headers=editor)
        denied = await http.post(STAGE, headers=editor, json=stand.candidate)

    assert [result.status_code for result in releases] == [201, 201]
    assert selection.status_code == 200
    assert current.json()["mode"] == "unprotected"
    assert current.json()["revision"] == 0
    assert current.json()["default_version"] == releases[0].json()["graph_version_id"]
    assert named.json()["can_stage"]
    assert not named.json()["decision_maker"]
    assert not admin.json()["decision_maker"]
    assert staged.status_code == 200
    assert forbidden.status_code == denied.status_code == 403


@pytest.mark.asyncio
async def test_trial_capacity_and_history_survive_protection_changes(
    stand: Stand,
    tmp_path: Path,
) -> None:
    config = stand.settings
    editor = headers(stand.editor)
    await stand.configure(config)
    next_config = config.model_copy(update={"expected_revision": 1})
    submissions = [
        document(tmp_path, SOURCE.replace("Return", f"Trial {index}. Return"))
        | {"expected_revision": 1}
        for index in range(33)
    ]

    async with stand.http(config) as initial:
        receipts = [
            await initial.post(STAGE, headers=editor, json=body)
            for body in submissions[:16]
        ]
    first_log = stand.capture.finish()
    with captured(
        COMPONENT, LoggingSettings(level=Level.DEBUG), "reopened", stand.clock.now
    ) as capture:
        reopened = replace(stand, capture=capture)
        await reopened.configure(config)
        async with reopened.http(config) as http:
            receipts.extend(
                [
                    await http.post(STAGE, headers=editor, json=body)
                    for body in submissions[16:]
                ]
            )
            replay = await http.post(
                STAGE, headers=headers(stand.reviewer), json=submissions[0]
            )
            await reopened.configure(next_config)
            locked = await http.get(STAGE, headers=editor)
        async with reopened.http(next_config) as updated:
            newest = await updated.post(
                STAGE, headers=editor, json=submissions[-1] | {"expected_revision": 2}
            )
            history = await updated.get(STAGE, headers=editor)
            original = await updated.post(
                STAGE,
                headers=headers(stand.reviewer),
                json=submissions[0] | {"expected_revision": 2},
            )
        second_log = capture.finish()

    diagnostic_text = json.dumps(first_log + second_log)
    assert "Classify the customer" not in diagnostic_text
    assert stand.editor not in diagnostic_text
    assert stand.reviewer not in diagnostic_text
    assert all(result.status_code == 200 for result in receipts[:32])
    assert receipts[32].status_code == 409
    assert replay.json() == original.json() == receipts[0].json()
    assert original.json()["author_id"] == stand.author
    assert original.json()["registered_revision"] == 1
    assert locked.json()["mode"] == "locked"
    assert newest.json()["number"] == 33
    assert newest.json()["registered_revision"] == 2
    assert history.json()["candidates"] == [
        newest.json(),
        *(item.json() for item in reversed(receipts[1:32])),
    ]


@pytest.mark.asyncio
async def test_startup_refuses_unavailable_snapshot(database: Database) -> None:
    engine = database.reader_engine.sync_engine

    def reject(
        connection: object, cursor: object, statement: str, *args: object
    ) -> None:
        if "FROM namespace" in statement:
            raise DatabaseSnapshotRejected(DatabaseSnapshotFailure.UNAVAILABLE)

    sql_event.listen(engine, "before_cursor_execute", reject)
    try:
        with pytest.raises(TeamServerConfigError, match="database_unavailable"):
            await verify_team_database(database, "default")
    finally:
        sql_event.remove(engine, "before_cursor_execute", reject)

    assert database.units_in_flight() == 0
