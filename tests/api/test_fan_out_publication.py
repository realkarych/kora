from collections import Counter
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from kora.__main__ import serving_deployment_preparer
from kora.client import KoraClient
from kora.client.documents import graph_deployment
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.graph import CompiledGraph, compile_graph
from kora.ir.json import JsonObject
from kora.models.graphs import DeployRequest
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_database, prepare_directory
from tests.api.personal_dag_support import api_capture, storage_dir
from tests.api.support import lifespan
from tests.api.test_infra_graphs_e2e import start_run
from tests.api.test_personal_extensions import LocalService, worker

__all__ = ["api_capture", "storage_dir"]

EXAMPLE = Path(__file__).resolve().parents[2] / "examples/fan-out/graph.py"


def _request(root: Path, limit: int | None) -> DeployRequest:
    path = EXAMPLE
    if limit is not None:
        original = EXAMPLE.read_text()
        bounded = original.replace("body=copy_row", f"body=copy_row, max_items={limit}")
        assert bounded != original
        path = root / "bounded.py"
        path.write_text(bounded)
    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph), compiled
    return graph_deployment(compiled.document).request


@asynccontextmanager
async def _personal(
    root: Path, capture: Capture, token: str | None = None
) -> AsyncGenerator[tuple[KoraClient, LocalService, str], None]:
    clock = SystemClock()
    settings, exists = prepare_directory(root)
    issued = await prepare_database(settings, exists, clock)
    if token is None:
        token = issued.cli_credential
        assert token is not None
    else:
        assert exists
        assert issued.cli_credential is None
    database = Database(settings, observe_sqlite_serving=True)
    try:
        service = LocalService(
            database, root / "unused", clock, capture.diagnostics, environment={}
        )
        async with serving_deployment_preparer(clock) as preparer:
            app = service.application(preparer)
            async with (
                lifespan(app),
                KoraClient("http://127.0.0.1", token, asgi_app=app) as client,
            ):
                await service.recover()
                yield client, service, token
    finally:
        await database.close_sqlite_serving()


@pytest.mark.asyncio
async def test_explicit_64_slot_fan_out_preflights_without_publishing(
    storage_dir: Path, api_capture: Capture
) -> None:
    request = _request(storage_dir, 64)

    async with _personal(storage_dir, api_capture) as (client, _, _):
        checked = (await client.preflight("default", request)).response
        listing = (await client.list_launchable_graphs("default")).response

    assert checked.installation.valid
    assert not listing.items


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [None, 3], ids=["default", "three"])
async def test_personal_fan_out_runs_published_slots_after_restart(
    storage_dir: Path, api_capture: Capture, limit: int | None
) -> None:
    request = _request(storage_dir, limit)
    params: JsonObject = {"items": [{"id": "red", "count": 2}, {"id": "blue"}]}
    slots = 64 if limit is None else limit

    async with _personal(storage_dir, api_capture) as (client, _, token):
        checked = (await client.preflight("default", request)).response
        published = (await client.deploy("default", request)).response
    async with _personal(storage_dir, api_capture, token) as (client, service, _):
        restored = (await client.get_launchable_graph("default", "copy_ids")).response
        async with worker(service):
            run_id = await start_run(client, "copy_ids", "two-rows", params)
        result = (await client.get_run_result("default", run_id)).response
        costs = (await client.get_run_cost("default", run_id)).response
        skipped: Counter[str | None] = Counter()
        cursor = None
        while True:
            page = (
                await client.list_run_events("default", run_id, cursor=cursor)
            ).response
            skipped.update(e.node_path for e in page.items if e.kind == "node.skipped")
            cursor = page.next_cursor
            if cursor is None:
                break

    assert checked.installation.valid
    assert checked.ir_digest == published.ir_digest
    assert published.number == 1
    assert not published.reused
    assert (
        published.graph_version_id
        == restored.graph_version_id
        == result.graph_version_id
    )
    assert result.node_path == "rows"
    assert result.output == {"items": [{"id": "red"}, {"id": "blue"}]}
    assert sorted(
        (step.node_path, attempt.number, attempt.status)
        for step in costs.nodes
        for attempt in step.attempts
    ) == [
        ("rows", 1, "succeeded"),
        ("rows__batch", 1, "succeeded"),
        ("rows__item0", 1, "succeeded"),
        ("rows__item1", 1, "succeeded"),
    ]
    assert skipped == {f"rows__item{i}": 1 for i in range(2, slots)}
