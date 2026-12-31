import asyncio
import json
import sys
from pathlib import Path
from urllib.parse import unquote

import pytest
from sqlalchemy import select

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import (
    fan_out_item,
    graph_state_entry,
    personal_notification_delivery,
)
from kora.graph import CompiledGraph, compile_graph
from kora.ir.json import JsonObject
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.plugins.harness.workspace import AgentWorkspace
from kora.protocols.publisher import GitHubIssueTarget
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.personal_repositories import PersonalRepositories
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_mcp import running_worker
from tests.api.personal_wave2_support import LOOP
from tests.api.test_personal_publication import Tracker, action, fixture, submission
from tests.api.test_report_scenario import recorded_service
from tests.client.support import running_app
from tests.plugins.publisher.test_live import ISSUE, PAT, PR, ROOT
from tests.plugins.vcs.git_support import git
from tests.plugins.vcs.test_personal_worktree import checkout
from tests.support.github_host import Reply, response

__all__ = ["api_capture", "preparer", "storage_dir"]
GRAPHS = Path(__file__).resolve().parents[2] / "infra" / "graphs"
LABELS = ("type:enhancement", "type:design")


def definition(name: str) -> DeployRequest:
    result = compile_graph(GRAPHS / name / "graph.py")
    assert isinstance(result, CompiledGraph), result
    return DeployRequest(graph=name, ir=OpaqueObject(result.document), resources=())


async def start_run(
    client: KoraClient,
    name: str,
    key: str,
    params: JsonObject,
    *,
    target: str | None = None,
    fails: bool = False,
) -> str:
    request = (
        TriggerRequest(params=OpaqueObject(params))
        if target is None
        else TriggerRequest(params=OpaqueObject(params), rotation_target_id=target)
    )
    start = (await client.trigger("default", name, request, key)).response
    assert isinstance(start, AcceptedRun)
    async with asyncio.timeout(240):
        while True:
            events = (
                await client.list_run_events("default", start.run_id)
            ).response.items
            status = next(
                (
                    item.kind
                    for item in events
                    if item.kind in ("run.succeeded", "run.failed")
                ),
                None,
            )
            if status:
                assert status == ("run.failed" if fails else "run.succeeded"), [
                    (item.kind, item.node_path, item.reason) for item in events
                ]
                return start.run_id
            await asyncio.sleep(0.1)


def project(root: Path) -> PersonalRepositories:
    checkout(root)
    repo = root / "demo"
    git(root, "branch", "-M", "master", cwd=repo)
    profile = {
        "argv": [sys.executable, "-c", "assert open('data').read()!='bad'"],
        "max_timeout_seconds": 600,
    }
    return PersonalRepositories.configured(
        json.dumps(
            {
                "project": {
                    "path": str(repo),
                    "refs": ["master"],
                    "commands": {"suite": profile},
                }
            }
        ),
        "/usr/bin:/bin",
        root,
    )


@pytest.mark.asyncio
async def test_dead_code(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    root = storage_dir.resolve()
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential
    projects = project(root)
    repo = root / "demo"
    initial = git(root, "rev-parse", "HEAD", cwd=repo)
    request = definition("dead_code")
    turns: list[str] = []
    commits: list[str] = []
    phase = "bad"

    def edit(space: AgentWorkspace) -> None:
        commits.append(git(root, "rev-parse", "HEAD", cwd=space.root))
        if len(commits) == 1:
            git(root, "commit", "--allow-empty", "-m", "advance", cwd=repo)
        elif len(commits) in (4, 7, 11):
            (space.root / "data").write_text(phase)
        elif len(commits) in (8, 12):
            assert (space.root / "data").read_text() == phase

    def answer(prompt: str) -> tuple[str, None]:
        if len(turns) == 1:
            return "{}", None
        if prompt.startswith("Audit"):
            return '{"evidence":"unused","proven":true,"key":"unused-code"}', None
        return '{"evidence":"confirmed","approved":true}', None

    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        answer,
        turns,
        asyncio.Queue(),
        projects=projects,
        edit=edit,
    )

    try:
        with fixture(root, PR, api_capture) as (host, binding):
            service.bindings[PR.name] = binding
            async with (
                running_app(service.application(preparer)) as url,
                running_worker(service),
                KoraClient(url, issued.cli_credential) as client,
            ):
                await client.deploy("default", request)
                bad = await start_run(client, request.graph, "bad", {}, fails=True)
                events = (await client.list_run_events("default", bad)).response.items
                assert not host.writes
                phase = "good"
                head = git(root, "rev-parse", "HEAD", cwd=repo)
                first = await start_run(client, request.graph, "good", {})
                created = await action(client, first)
                git(root, "commit", "--allow-empty", "-m", "next", cwd=repo)
                other = git(root, "rev-parse", "HEAD", cwd=repo)
                phase = "other"
                second = await start_run(client, request.graph, "repeat", {})
                reused = await action(client, second)
    finally:
        await database.close_sqlite_serving()

    assert commits == [initial] * 4 + [head] * 3 + [created.bound_commit_sha] + [
        other
    ] * 3 + [reused.bound_commit_sha]
    assert len({initial, head, other}) == 3
    assert any(e.node_path == "verify" and e.kind == "attempt.failed" for e in events)
    assert created.number == reused.number == 7
    assert reused.publication_status == "reused"
    assert [body["draft"] for path, body in host.writes if path == ROOT + "/pulls"] == [
        True
    ]


@pytest.mark.asyncio
async def test_component_hardening(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    root = storage_dir.resolve()
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential
    request = definition("component_hardening")
    turns: list[str] = []
    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        [
            '{"evidence":"none","key":"none","proven":false}',
            '{"approved":false,"evidence":"none"}',
        ]
        * 5,
        turns,
        asyncio.Queue(),
        projects=project(root),
        edit=lambda _: None,
    )
    order: list[str] = []
    actions: list[object] = []

    try:
        async with (
            running_app(service.application(preparer)) as url,
            running_worker(service),
            KoraClient(url, issued.cli_credential) as client,
        ):
            await client.deploy("default", request)
            preflight = await client.preflight("default", request)
            before = await client.get_rotation("default", request.graph)
            for index, target in enumerate((None, "cli", None, None, None)):
                run = await start_run(
                    client, request.graph, f"run-{index}", {}, target=target
                )
                snapshot = await client.get_rotation("default", request.graph)
                order.append(str(snapshot.document["next_target_id"]))
                actions.extend(
                    (await client.list_run_actions("default", run)).response.items
                )
    finally:
        await database.close_sqlite_serving()

    assert not preflight.response.installation.valid
    assert before.document["selection_count"] == 0
    assert order == ["ui", "ui", "cli", "api", "ui"]
    assert not actions
    assert len(turns) == 10
    for prompt, component in zip(
        turns[::2], ("api", "cli", "ui", "cli", "api"), strict=True
    ):
        assert f'"id":"{component}"' in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("graph_name", ["dead_code", "component_hardening"])
async def test_coding_recipes_finish_cleanly_when_edit_declines_change(
    graph_name: str,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    root = storage_dir.resolve()
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential
    checkout(root)
    repo = root / "demo"
    git(root, "branch", "-M", "master", cwd=repo)
    initial_data = (repo / "data").read_text()
    suite_profile = {
        "argv": [
            sys.executable,
            "-c",
            f"assert open('data').read() != {initial_data!r}",
        ],
        "max_timeout_seconds": 300,
    }
    projects = PersonalRepositories.configured(
        json.dumps(
            {
                "project": {
                    "path": str(repo),
                    "refs": ["master"],
                    "commands": {"suite": suite_profile},
                }
            }
        ),
        "/usr/bin:/bin",
        root,
    )
    request = definition(graph_name)
    turns: list[str] = []
    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        [
            '{"evidence":"confirmed candidate","key":"candidate-1","proven":true}',
            '{"evidence":"looks real","approved":true}',
            '{"evidence":"leaving tree unchanged","approved":false}',
        ],
        turns,
        asyncio.Queue(),
        projects=projects,
        edit=lambda _: None,
    )

    try:
        async with (
            running_app(service.application(preparer)) as url,
            running_worker(service),
            KoraClient(url, issued.cli_credential) as client,
        ):
            await client.deploy("default", request)
            run_id = await start_run(
                client, request.graph, f"no-change-{graph_name}", {}
            )
            events = (await client.list_run_events("default", run_id)).response.items
            result = (await client.get_run_result("default", run_id)).response
            actions = (await client.list_run_actions("default", run_id)).response.items
    finally:
        await database.close_sqlite_serving()

    assert len(turns) == 3
    assert result.output == {"reason": "leaving tree unchanged"}
    assert not actions
    assert any(
        e.kind == "branch.selected"
        and e.node_path == "edited"
        and e.selected_targets == ("no_change",)
        for e in events
    )
    assert not any(
        e.node_path in ("verify", "review", "publish", "withheld")
        and e.kind in ("attempt.started", "node.succeeded", "node.failed")
        for e in events
    )


class LabelTracker(Tracker):
    def get(self, path: str, authorization: str, origin: str) -> Reply:
        if (
            path.startswith(ROOT + "/labels/")
            and (label := unquote(path.rsplit("/", 1)[1])) in LABELS
        ):
            assert authorization == "Bearer " + PAT
            self.reads.append(path)
            return response(200, {"name": label})
        return super().get(path, authorization, origin)

    def post(self, path: str, authorization: str, payload: JsonObject) -> Reply | None:
        result = super().post(path, authorization, payload)
        if path == ROOT + "/issues":
            assert self.issue is not None
            assert payload["labels"] == list(LABELS)
            self.issue["labels"] = [{"name": label} for label in LABELS]
            return response(201, self.issue)
        return result


@pytest.mark.asyncio
async def test_discovery_preflight_requires_media_and_harness(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential
    request = definition("video_ideas")
    loop = submission(storage_dir / "loop.py", LOOP, "workflow")
    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        [],
        [],
        asyncio.Queue(),
        environment={"HOME": str(storage_dir)},
    )
    del service.executables["codex"]

    try:
        async with (
            running_app(service.application(preparer)) as url,
            KoraClient(url, issued.cli_credential) as client,
        ):
            result = (await client.preflight("default", request)).response.installation
            nested = (await client.preflight("default", loop)).response.installation
    finally:
        await database.close_sqlite_serving()

    assert not result.valid
    assert any(
        error.node == "sources" and "KORA_MEDIA_ROOT" in str(error.hint)
        for error in result.errors
    )
    assert any("harness" in str(error.hint) for error in result.errors)
    assert any(
        error.path == ("graph", "subgraphs", "refine_body", "nodes", "seed", "config")
        and "harness" in str(error.hint)
        for error in nested.errors
    )


@pytest.mark.asyncio
async def test_video_ideas(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    root = storage_dir.resolve()
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential
    request = definition("video_ideas")
    media = root / "media"
    media.mkdir()
    (media / "demo").mkdir()
    (media / "demo" / "clip.mp4").mkdir()
    (media / "demo" / "link.mp4").symlink_to("0.mp4")
    skill = root / ".codex" / "skills" / "video-understanding" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("Inspect attached videos.")
    data = b"\x00\x00\x00\x14ftypisom" + bytes(8)
    (media / "demo" / "9.mp4").write_bytes(b"invalid")
    for index in range(9):
        (media / "demo" / f"{index}.mp4").write_bytes(data + bytes([index]))
    turns: list[str] = []
    staged: list[Path] = []

    def inspect(space: AgentWorkspace) -> None:
        [video] = space.media
        assert video.stat().st_mode & 0o777 == 0o400
        assert video.read_bytes().startswith(data)
        assert space.skills == (skill,)
        assert space.mcp_servers == ("video-understanding",)
        assert space.mcp
        staged.append(video)

    def answer(prompt: str) -> tuple[str, None]:
        if len(turns) == 1:
            return '{"ideas":[]}', None
        return (
            '{"ideas":[{"title":"Add shortcuts","body":"0:32 demo"'
            ',"key":"shortcuts","score":7}]}',
            None,
        )

    target = GitHubIssueTarget.model_validate(
        ISSUE.model_dump() | {"allowed_labels": LABELS}
    )
    params: JsonObject = {"channels": ["demo"]}
    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        answer,
        turns,
        asyncio.Queue(),
        edit=inspect,
        environment={"KORA_MEDIA_ROOT": str(media), "HOME": str(root)},
    )
    try:
        with fixture(root, target, api_capture, LabelTracker) as (host, binding):
            service.bindings[target.name] = binding
            async with (
                running_app(service.application(preparer)) as url,
                running_worker(service),
                KoraClient(url, issued.cli_credential) as client,
            ):
                missing = await client.preflight("default", request)
                (root / ".codex" / "config.toml").write_text(
                    '[mcp_servers.video-understanding]\ncommand="/bin/echo"\n'
                )
                executable = storage_dir / "unused"
                executable.write_bytes(b"recorded")
                executable.chmod(0o700)
                ready = await client.preflight("default", request)
                assert ready.response.installation.valid, ready.response.installation
                await client.deploy("default", request)
                run = await start_run(client, request.graph, "first", params)
                async with asyncio.timeout(35):
                    while (
                        await action(client, run)
                    ).notification_status != "delivered":
                        await asyncio.sleep(0.05)
                inbox = await client.list_personal_inbox("default", status="unread")
                async with database.read_snapshot() as reader:
                    seen = set(
                        await reader.scalars(select(graph_state_entry.c.entry_key))
                    )
                    states = list(
                        await reader.scalars(
                            select(fan_out_item.c.status).where(
                                fan_out_item.c.state_key == "seen_videos"
                            )
                        )
                    )
                    delivery = (
                        (await reader.execute(select(personal_notification_delivery)))
                        .mappings()
                        .one()
                    )
                (media / "demo" / "9.mp4").write_bytes(data + b"9")
                await start_run(client, request.graph, "again", params)
                await start_run(client, request.graph, "empty", params)
    finally:
        await database.close_sqlite_serving()

    assert not missing.response.installation.valid
    assert "MCP" in str(missing.response.installation.errors)
    assert seen == {f"demo/{i}.mp4" for i in range(9)}
    assert states.count("succeeded") == 9
    assert states.count("failed") == 1
    assert len(turns) == 10
    assert '"id":"demo/9.mp4"' in turns[-1]
    assert not any(path.exists() for path in staged)
    assert len(inbox.response.items) == 1
    assert len(host.comments) == 1
    assert "@alice" in str(host.comments)
    assert delivery["attempts"] == 2
    assert sum(path == ROOT + "/issues" for path, _ in host.writes) == 1
