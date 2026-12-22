import asyncio
import json
from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_database, prepare_directory
from tests.api.deployment_cases import preparer
from tests.api.personal_mcp import running_worker
from tests.api.support import api_capture, storage_dir
from tests.api.test_report_scenario import recorded_service
from tests.cli.process import kora
from tests.client.support import running_app

__all__ = ["api_capture", "preparer", "storage_dir"]


@pytest.mark.asyncio
async def test_branch_value_limit_is_visible_on_the_run_node_and_result(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    ids = [f"A{i}" for i in range(254)]
    answers = [json.dumps({"ids": ids[:count]}) for count in (253, 254)]
    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir, database, clock, api_capture, answers, [], asyncio.Queue()
    )
    args = [
        "run",
        "examples/match-request/graph.py",
        "--param",
        'request="private-request"',
        "--param",
        "items=" + json.dumps([{"id": item} for item in ids]),
    ]
    try:
        async with running_app(service.application(preparer)) as origin:
            await service.recover()
            env = {
                "KORA_URL": origin,
                "KORA_TOKEN": issued.cli_credential,
                "KORA_NAMESPACE": "default",
            }

            async with running_worker(service):
                success = await kora([*args, "--json"], env)
                failed = await kora([*args, "--idempotency-key", "limit"], env)
                replay = await kora(
                    [*args, "--json", "--idempotency-key", "limit"], env
                )
            details = json.loads(replay.stdout)["error"]["details"]
            run_id = details["run_id"]
            async with KoraClient(origin, issued.cli_credential) as client:
                events = (await client.list_run_events("default", run_id)).response
            read = await kora(["result", run_id, "--wait"], env)
    finally:
        await database.close_sqlite_serving()

    assert success.code == 0
    assert json.loads(success.stdout)["output"]["suggested"] == ids[:253]
    assert failed.code == replay.code == read.code == 1
    assert failed.stdout == replay.stderr == read.stdout == b""
    assert details["reason"] == "run_failed"
    assert details["failure_reason"] == "cel_bound_exceeded"
    assert [
        (item.kind, item.node_path, item.reason)
        for item in events.items
        if item.kind.endswith(".failed")
    ] == [
        ("run.failed", None, "cel_bound_exceeded"),
        ("node.failed", "decide", "cel_bound_exceeded"),
    ]
    for error in (failed.stderr, read.stderr):
        assert b"node_path: decide" in error
        assert b"failure_reason: cel_bound_exceeded" in error
        assert b"256 values" in error
        assert b"4096 bytes" in error
        assert b"private-request" not in error
    assert b"private-request" not in replay.stdout
