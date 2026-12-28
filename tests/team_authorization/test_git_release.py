import json
import socket
import subprocess
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import insert, select

from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.authentication import authentication_context
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import graph, run
from kora.db.team_authentication import TeamDirectory
from kora.engine.graph_accounts import GraphAccounts
from kora.engine.team_execution import TeamExecution
from kora.ir.json import JsonObject, JsonValue
from kora.models.graphs import DeployResponse, OpaqueObject
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.models.schedules import ScheduleCommand
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.standalone.team_authentication import team_routes
from tests.api.deployment_cases import preparer, write_graph
from tests.api.support import RequestIds, api_capture, deployment_services
from tests.cli.process import kora
from tests.cli.test_compile_command import compile_json, saved_documents
from tests.client.support import write_tls_material
from tests.db.seed import Seeder
from tests.engine.graph_output_cases import child
from tests.mcp.session import StdioSession, start
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.team import membership
from tests.plugins.authentication.test_oidc import client, signer
from tests.plugins.vcs.git_support import git, seeded_environment
from tests.team_authorization.test_team_browser import CALLBACK, person
from tests.team_authorization.test_team_clients import serve

__all__ = ["api_capture", "client", "preparer", "signer"]
EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
EXTRACT = EXAMPLES / "graph-from-git.sh"
SOURCE = "team graphs/graph.py"
GRAPH = "support_topic"


def commit(repo: Path, data: bytes) -> str:
    (repo / SOURCE).write_bytes(data)
    git(repo, "add", SOURCE, cwd=repo)
    git(repo, "commit", "-m", "Review feedback graph", cwd=repo)
    return git(repo, "rev-parse", "HEAD", cwd=repo)


def extract(
    repo: Path, revision: str, path: str = SOURCE
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [str(EXTRACT), revision, path],
        cwd=repo,
        env=seeded_environment(repo),
        capture_output=True,
        timeout=15,
        check=False,
    )


def test_git_example_requires_a_commit_and_regular_bounded_source(
    tmp_path: Path,
) -> None:
    git(tmp_path, "init", cwd=tmp_path)
    (tmp_path / SOURCE).parent.mkdir()
    (tmp_path / "link.py").symlink_to(SOURCE)
    git(tmp_path, "add", "link.py", cwd=tmp_path)
    oversized = commit(tmp_path, b"x" * 65537)
    revision = commit(tmp_path, b"x" * 65536)
    blob = git(tmp_path, "rev-parse", f"{revision}:{SOURCE}", cwd=tmp_path)

    boundary = extract(tmp_path, revision)
    refused = [
        extract(tmp_path, ref, path)
        for ref, path in [
            ("HEAD", SOURCE),
            (revision[:12], SOURCE),
            (blob, SOURCE),
            (revision, "link.py"),
            (revision, "missing.py"),
            (oversized, SOURCE),
        ]
    ]

    assert boundary.returncode == 0
    assert boundary.stdout == b"x" * 65536
    assert all(result.returncode != 0 and not result.stdout for result in refused)


async def operate(
    session: StdioSession, name: str, **arguments: JsonValue
) -> JsonObject:
    response = await session.request(
        "tools/call",
        {
            "name": "kora_" + name,
            "arguments": {"namespace": "default", "graph": GRAPH, **arguments},
        },
    )
    return child(response, "result", "structuredContent")


@asynccontextmanager
async def tools(env: dict[str, str], server: str) -> AsyncGenerator[StdioSession]:
    session = await start(env, server)
    try:
        yield session
    finally:
        code, _ = await session.close()
        assert code == 0


@dataclass(repr=False)
class Team:
    namespace: str
    clock: AuthorityClock
    editor: dict[str, str]
    operator: dict[str, str]
    authoring: StdioSession
    operating: StdioSession
    reader: KoraClient


async def redeploy_yaml(team: Team, path: Path, ir: JsonObject) -> JsonObject:
    expected_digest = sha256(
        json.dumps(ir, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    path.write_text(
        "".join(
            f"{key}: {json.dumps(value, ensure_ascii=False)}\n"
            for key, value in ir.items()
        ),
        encoding="utf-8",
    )

    cli = await kora(["deploy", str(path), "--json"], team.editor)
    mcp = await team.authoring.call(path)
    status = cli.code, mcp.get("isError", False)

    assert status == (0, False)
    receipt = child(mcp, "structuredContent")
    assert receipt == json.loads(cli.stdout)
    assert receipt["ir_digest"] == expected_digest
    return receipt


@pytest_asyncio.fixture
async def team_clients(
    database: Database,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    tmp_path: Path,
) -> AsyncGenerator[Team]:
    author = await person(database, directory, "author")
    colleague = await person(database, directory, "colleague")
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        for owner, grant in (
            (author, membership(namespace, editor=True)),
            (colleague, membership(namespace, viewer=True, operator=True)),
        ):
            await writer.execute(
                insert(directory.membership).values(
                    owner_id=owner, **grant.model_dump(), **seed.stamps()
                )
            )
    clock = AuthorityClock()
    ctx = replace(authentication_context(api_capture), clock=clock)
    profile = TeamExecution(
        "codex", "local", "worker", "incarnation", "domain", lambda: True
    )
    services = replace(
        deployment_services(database, preparer, "codex"), team_execution=profile
    )
    tls = write_tls_material(tmp_path)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"https://127.0.0.1:{listener.getsockname()[1]}"
        async with AsyncClient(trust_env=False) as transport:
            team = team_routes(
                origin,
                ConsoleAssets(b"doc", {}),
                database,
                clock,
                replace(client, redirect_uri=origin + CALLBACK),
                transport,
            )
            app = create_application(
                team.authenticator,
                api_capture.diagnostics,
                clock,
                RequestIds(),
                services,
                team=team,
            )
            publish_cli = await team.issue(author, "cli", ctx)
            publish_mcp = await team.issue(author, "mcp", ctx)
            start_cli = await team.issue(colleague, "cli", ctx)
            start_mcp = await team.issue(colleague, "mcp", ctx)
            env = {
                "KORA_URL": origin,
                "KORA_CA_BUNDLE": str(tls.authority),
                "KORA_NAMESPACE": "default",
            }
            async with (
                serve(app, listener, tls),
                tools(
                    env | {"KORA_MCP_TOKEN": publish_mcp.token}, "authoring"
                ) as authoring,
                tools(
                    env | {"KORA_MCP_TOKEN": start_mcp.token}, "operating"
                ) as operating,
                KoraClient(origin, start_cli.token, ca_bundle=tls.authority) as reader,
            ):
                yield Team(
                    namespace,
                    clock,
                    env | {"KORA_TOKEN": publish_cli.token},
                    env | {"KORA_TOKEN": start_cli.token},
                    authoring,
                    operating,
                    reader,
                )


@pytest.mark.asyncio
async def test_publish_reviewed_commits_and_keep_the_selected_version(
    database: Database, accounts: GraphAccounts, team_clients: Team, tmp_path: Path
) -> None:
    team = team_clients
    repo = tmp_path / "local"
    (repo / SOURCE).parent.mkdir(parents=True)
    git(repo, "init", cwd=repo)
    original = (EXAMPLES / "support-topic/graph.py").read_bytes()
    updated = original.replace(b"message: str", b"ticket: str").replace(
        b"A customer", "A café customer".encode()
    )
    first = commit(repo, original)
    second = commit(repo, updated)
    git(repo, "replace", first, second, cwd=repo)
    dirty = updated.replace(b"ticket: str", b"draft: str")
    (repo / SOURCE).write_bytes(dirty)
    old, new = tmp_path / "first.py", tmp_path / "second.py"

    old.write_bytes(extract(repo, first).stdout)
    new.write_bytes(extract(repo, second).stdout)
    compiled = await compile_json(old)
    document = tmp_path / "graph.json"
    document.write_bytes(compiled.stdout)
    published = await kora(["deploy", str(document), "--json"], team.editor)
    release = DeployResponse.model_validate_json(published.stdout)
    async with database.transaction() as writer:
        graph_id = await writer.scalar(select(graph.c.id))
        assert isinstance(graph_id, str)
        await accounts.set_enabled(
            writer, team.namespace, graph_id, True, team.clock.now()
        )
    card = await operate(team.operating, "launchable_graphs")
    version = card["graph_version_id"]
    assert isinstance(version, str)
    started = await kora(
        [
            "trigger",
            GRAPH,
            "--graph-version",
            version,
            "--json",
            "--param",
            'message="Late delivery"',
            "--idempotency-key",
            "first",
        ],
        team.operator,
    )
    same = child(await team.authoring.compile(old), "structuredContent")
    repeated = await team.authoring.call(write_graph(tmp_path, "same.json", same))
    changed = child(await team.authoring.compile(new), "structuredContent")
    next_file = write_graph(tmp_path, "next.json", changed)
    deployed = child(await team.authoring.call(next_file), "structuredContent")
    earlier = await team.authoring.call(document)
    first_yaml = await redeploy_yaml(team, tmp_path / "first.yaml", same)
    replay = await operate(
        team.operating,
        "trigger",
        graph_version=version,
        params={"message": "Late delivery"},
        idempotency_key="first",
    )
    listing = await team.reader.list_launchable_graphs("default")
    current = await team.reader.get_launchable_graph("default", GRAPH)
    default = await team.reader.trigger(
        "default",
        GRAPH,
        TriggerRequest(params=OpaqueObject({"ticket": "Double charge"})),
        "second",
    )
    newer = current.response.graph_version_id
    weekly = ScheduleCommand(
        namespace="default",
        graph=GRAPH,
        action="set",
        graph_version=newer,
        day="fri",
        time="09:00",
        timezone="Europe/Moscow",
        params=OpaqueObject({"ticket": "Scheduled"}),
    )
    scheduled = await team.reader.schedule(weekly)
    rollback = [
        "set-default",
        GRAPH,
        "--graph-version",
        version,
        "--expected-graph-version",
        newer,
        "--json",
    ]
    denied = await kora(rollback, team.operator)
    selected = await kora(rollback, team.editor)
    stale = await operate(
        team.authoring,
        "set_default",
        graph_version=version,
        expected_graph_version=newer,
    )
    forward = await operate(
        team.authoring,
        "set_default",
        graph_version=newer,
        expected_graph_version=version,
    )
    restored = await operate(
        team.authoring,
        "set_default",
        graph_version=version,
        expected_graph_version=newer,
    )
    reused = await team.authoring.call(next_file)
    second_yaml = await redeploy_yaml(team, tmp_path / "second.yml", changed)
    after = await team.reader.list_launchable_graphs("default")
    details = await team.reader.get_launchable_graph("default", GRAPH)
    replayed = await operate(
        team.operating,
        "trigger",
        params={"ticket": "Double charge"},
        idempotency_key="second",
    )
    fresh = await operate(
        team.operating, "trigger", params={"message": "Refund"}, idempotency_key="third"
    )
    explicit = await operate(
        team.operating,
        "trigger",
        graph_version=newer,
        params={"ticket": "Missing parcel"},
        idempotency_key="fourth",
    )
    shown = await team.reader.schedule(
        ScheduleCommand(namespace="default", graph=GRAPH, action="show")
    )
    documents = await saved_documents(database)
    async with database.read_transaction() as connection:
        rows = await connection.execute(select(run.c.id, run.c.graph_version_id))
        runs = {key: value for key, value in rows}

    assert dirty != updated
    assert (old.read_bytes(), new.read_bytes(), (repo / SOURCE).read_bytes()) == (
        original,
        updated,
        dirty,
    )
    assert compiled.code == published.code == started.code == 0
    assert documents == [json.loads(compiled.stdout), changed]
    assert same == documents[0]
    for source, ir in zip((original, updated), documents, strict=True):
        definition = child(ir, "graph")
        assert (definition["namespace"], definition["id"]) == ("default", GRAPH)
        assert (
            child(ir, "meta")["source_digest"] == "sha256:" + sha256(source).hexdigest()
        )
    canonical = json.dumps(
        json.loads(compiled.stdout), sort_keys=True, separators=(",", ":")
    ).encode("ascii")
    assert release.ir_digest == sha256(canonical).hexdigest()
    assert release.number == 1
    assert not release.reused
    assert (
        repeated["structuredContent"]
        == earlier["structuredContent"]
        == first_yaml
        == {**json.loads(published.stdout), "reused": True}
    )
    assert card == {
        "graph": GRAPH,
        "number": 1,
        "graph_version_id": release.graph_version_id,
        "params_schema": child(documents[0], "graph", "params"),
    }
    assert deployed["number"] == 2
    assert deployed["reused"] is False
    assert deployed["graph_version_id"] != version
    assert listing.document["items"] == [
        {
            "graph": GRAPH,
            "number": 2,
            "graph_version_id": deployed["graph_version_id"],
        }
    ]
    assert current.response.graph_version_id == deployed["graph_version_id"]
    assert current.response.params_schema == child(changed, "graph", "params")
    assert replay == json.loads(started.stdout)
    initial = AcceptedRun.model_validate(replay)
    assert initial.graph_version_id == version
    assert isinstance(default.response, AcceptedRun)
    assert default.response.graph_version_id == deployed["graph_version_id"]
    assert denied.code == 1
    assert json.loads(denied.stdout)["error"]["code"] == "API005"
    assert selected.code == 0
    assert (
        restored
        == json.loads(selected.stdout)
        == {"graph": GRAPH, "number": 1, "graph_version_id": version}
    )
    assert child(stale, "error")["code"] == "API002"
    assert listing.document["items"] == [forward]
    assert child(reused, "structuredContent")["reused"] is True
    assert second_yaml == reused["structuredContent"] == {**deployed, "reused": True}
    assert after.document["items"] == [restored]
    assert details.document == card
    assert replayed == default.document
    assert fresh["graph_version_id"] == version
    assert explicit["graph_version_id"] == newer
    assert scheduled.response == shown.response
    assert shown.response.items[0].graph_version == newer
    assert runs == {
        item.run_id.removeprefix("run_"): item.graph_version_id.removeprefix("gv_")
        for item in (
            initial,
            default.response,
            AcceptedRun.model_validate(fresh),
            AcceptedRun.model_validate(explicit),
        )
    }
