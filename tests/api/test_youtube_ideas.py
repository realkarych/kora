import asyncio
import json
import re
from pathlib import Path

import pytest
from sqlalchemy import select

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import graph_state_entry
from kora.ir.json import JsonObject, JsonValue
from kora.plugins.harness.workspace import AgentWorkspace
from kora.protocols.publisher import GitHubIssueTarget
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_database, prepare_directory
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_mcp import running_worker
from tests.api.test_infra_graphs_e2e import (
    GRAPHS,
    LABELS,
    LabelTracker,
    project,
    start_run,
)
from tests.api.test_personal_publication import action, fixture, submission
from tests.api.test_report_scenario import recorded_service
from tests.cli.process import kora
from tests.client.support import running_app
from tests.plugins.publisher.test_live import ISSUE

__all__ = ["api_capture", "preparer", "storage_dir"]
SOURCE = GRAPHS / "youtube_ideas"
VIDEOS = tuple(f"Talk{index:07d}" for index in range(11))
MISSING = "Codex tried YouTube playback but no player tool was available."


def suggestion(ref: str, **changes: JsonValue) -> JsonObject:
    return {
        "title": "Compare saved runs",
        "problem": "Reviewers lose the earlier run when opening another.",
        "example": "Pin a baseline while opening a second trace.",
        "verify": "The baseline stays visible in both traces.",
        "key": "pin-baseline",
        "sources": [ref],
        **changes,
    }


@pytest.mark.asyncio
async def test_online_ideas_retry_unavailable_and_remember_only_watched(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    root = storage_dir.resolve()
    settings, exists = prepare_directory(storage_dir)
    clock = SystemClock()
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential
    executable = storage_dir / "unused"
    executable.write_bytes(b"recorded")
    executable.chmod(0o700)
    graph = (
        (SOURCE / "graph.py")
        .read_text()
        .replace("notify_inbox=True,", 'notify_inbox=True, notify_mentions=["alice"],')
    )
    request = submission(root / "graph.py", graph, "youtube_ideas")
    target = GitHubIssueTarget.model_validate(
        ISSUE.model_dump() | {"allowed_labels": LABELS}
    )
    views: list[str] = []
    turns: list[str] = []
    workspaces: list[bool] = []
    available = False
    invalid = True

    def check_diagnostics() -> None:
        records = api_capture.reader.drain_records()
        assert all(isinstance(record.get("event"), str) for record in records)
        diagnostics = json.dumps(records)
        assert str(root) not in diagnostics
        assert "query-canary" not in diagnostics
        assert MISSING not in diagnostics

    def inspect(space: AgentWorkspace) -> None:
        assert not space.media
        assert not space.video
        assert not space.images
        if (space.root / "data").exists():
            assert not space.mcp
            assert (space.root / "data").read_text() == "original\n"
            assert not (space.root / "private").exists()
        workspaces.append(space.mcp)

    def answer(prompt: str) -> tuple[str, None]:
        if "Use live web search" in prompt:
            found = [{"id": key} for key in (VIDEOS[0], *VIDEOS)]
            return json.dumps({"items": found, "errors": []}), None
        if "Read README.md" in prompt:
            assert not any(video in prompt for video in VIDEOS)
            assert "query-canary" not in prompt
            return '{"project":"Saved run details are shown one at a time."}', None
        if "Compare the recorded observations" in prompt:
            assert "Saved run details" in prompt
            ideas = [] if available else [suggestion("1.1"), suggestion("3.1")]
            if invalid:
                ideas = [suggestion("2.1")]
            return json.dumps({"ideas": ideas}), None
        assert "Watch the public YouTube video" in prompt
        results: list[dict[str, object]] = []
        for video in VIDEOS:
            if video not in prompt:
                continue
            views.append(video)
            error = (
                MISSING if video in (VIDEOS[1], VIDEOS[10]) and not available else ""
            )
            proof = {
                "second": 75,
                "observation": (
                    "The last slide thanks the audience."
                    if available
                    else "A pinned trace stays visible."
                ),
                "workflow": not available,
            }
            results.append(
                {
                    "id": video,
                    "duration": 0 if error else 240,
                    "error": error,
                    "evidence": [] if error else [proof],
                }
            )
        return json.dumps({"items": results}), None

    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        answer,
        turns,
        asyncio.Queue(),
        projects=project(root),
        edit=inspect,
        environment={"HOME": str(root)},
    )
    try:
        with fixture(root, target, api_capture, LabelTracker) as (host, binding):
            host.fail_comment = False
            service.bindings[target.name] = binding
            async with (
                running_app(service.application(preparer)) as url,
                running_worker(service),
                KoraClient(url, issued.cli_credential) as client,
            ):
                ready = (
                    await client.preflight("default", request)
                ).response.installation
                assert ready.valid, ready
                version = (
                    await client.deploy("default", request)
                ).response.graph_version_id
                installed = await kora(
                    [
                        "extensions",
                        "install",
                        version,
                        "checked",
                        str(SOURCE / "checked.py"),
                        "--json",
                    ],
                    {"KORA_STATE_DIR": str(storage_dir)},
                )
                assert installed.code == 0, installed

                rejected = await start_run(
                    client, request.graph, "uncited", {}, fails=True
                )
                failed = (await client.list_run_events("default", rejected)).response
                assert any(
                    event.node_path == "checked" and event.kind == "node.failed"
                    for event in failed.items
                )
                async with database.read_snapshot() as reader:
                    before = list(
                        await reader.scalars(select(graph_state_entry.c.entry_key))
                    )
                assert not before
                assert host.issue is None
                check_diagnostics()
                invalid = False
                first = await start_run(
                    client, request.graph, "mixed", {"query": "query-canary"}
                )
                async with asyncio.timeout(35):
                    while (
                        await action(client, first)
                    ).notification_status != "delivered":
                        await asyncio.sleep(0.05)
                check_diagnostics()
                pending = await start_run(client, request.graph, "missing", {})
                refusal = (await client.get_run_result("default", pending)).response
                check_diagnostics()
                available = True
                await start_run(client, request.graph, "recovered", {})
                check_diagnostics()
                again = await start_run(client, request.graph, "again", {})
                empty = (await client.get_run_result("default", again)).response
                inbox = await client.list_personal_inbox("default", status="unread")
                async with database.read_snapshot() as reader:
                    seen = set(
                        await reader.scalars(
                            select(graph_state_entry.c.entry_key).where(
                                graph_state_entry.c.state_key == "seen_youtube"
                            )
                        )
                    )

                check_diagnostics()
                assert views == [
                    *VIDEOS[:10],
                    *VIDEOS[:10],
                    VIDEOS[1],
                    VIDEOS[10],
                    VIDEOS[1],
                    VIDEOS[10],
                ]
                assert workspaces.count(True) == 4
                assert sum("Read README.md" in prompt for prompt in turns) == 3
                assert refusal.node_path == "no_evidence"
                assert MISSING in str(refusal.output)
                assert empty.output == {"items": []}
                assert seen == set(VIDEOS)
                assert host.issue
                body = str(host.issue["body"])
                for key in (VIDEOS[0], VIDEOS[2]):
                    assert (
                        body.count(f"https://www.youtube.com/watch?v={key}&t=75s") == 1
                    )
                assert VIDEOS[1] not in body
                assert MISSING not in body
                assert len(inbox.response.items) == 1
                assert len(host.comments) == 1
                assert "@alice" in str(host.comments)
    finally:
        await database.close_sqlite_serving()


@pytest.mark.asyncio
async def test_pi_missing_tools(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    root = storage_dir.resolve()
    settings, exists = prepare_directory(storage_dir)
    clock = SystemClock()
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential
    executable = storage_dir / "unused"
    executable.write_bytes(b"recorded")
    executable.chmod(0o700)
    code = (SOURCE / "graph.py").read_text()
    graph, changed = re.subn(
        r"Codex\(\s*disabled_features=\[[^]]+\]\s*\)",
        "Pi()",
        code.replace("import Codex", "import Codex, Pi").replace(
            'mode="live"', 'mode="dry_run"'
        ),
    )
    assert changed == 2
    request = submission(root / "pi.py", graph, "youtube_ideas")
    turns: list[str] = []
    no_search = "Pi tried to search YouTube but no search tool is installed."
    no_player = "Pi tried to open the video but no player is available."
    video = {"id": "TestSlot001"}
    refusal: JsonObject = {**video, "duration": 0, "evidence": [], "error": no_player}
    answers = [
        json.dumps({"items": [video], "errors": [no_search]}),
        json.dumps({"items": [video], "errors": []}),
        json.dumps({"items": [refusal]}),
    ]
    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        answers,
        turns,
        asyncio.Queue(),
        projects=project(root),
        edit=lambda _: None,
        additional_agents={"pi": executable},
        environment={"HOME": str(root)},
    )
    try:
        async with (
            running_app(service.application(preparer)) as url,
            running_worker(service),
            KoraClient(url, issued.cli_credential) as client,
        ):
            await client.deploy("default", request)

            first = await start_run(client, request.graph, "no-search", {})
            search = (await client.get_run_result("default", first)).response
            second = await start_run(client, request.graph, "no-player", {})
            playback = (await client.get_run_result("default", second)).response
            async with database.read_snapshot() as reader:
                seen = list(await reader.scalars(select(graph_state_entry.c.entry_key)))

            assert search.node_path == "no_new"
            assert search.output == {"items": [no_search]}
            assert playback.node_path == "no_evidence"
            assert playback.output == {"items": [refusal]}
            assert not seen
            assert len(turns) == 3
    finally:
        await database.close_sqlite_serving()
