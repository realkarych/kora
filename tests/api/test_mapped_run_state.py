from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import select

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.bootstrap import initialize
from kora.db.connection import Database
from kora.db.tables import fan_out_item, graph_state_entry, run
from kora.ir.json import JsonObject
from kora.models.run_cancellation import CancelRunRequest
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_directory
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_wave2_support import Workflow
from tests.api.test_fan_out_state import MAPPED
from tests.api.test_infra_graphs_e2e import start_run
from tests.api.test_personal_extensions import LocalService, worker
from tests.api.test_personal_publication import submission
from tests.cli.process import kora
from tests.client.support import running_app

__all__ = ["api_capture", "preparer", "storage_dir"]


REPORT = b"""import json, sys

batch = json.load(sys.stdin)["input"]["batch"]
print(json.dumps(batch))
"""

SOURCE = """
from pydantic import BaseModel
from kora.graph import (
    Copy, Export, Input, PARAMS, Project, Runtime, graph, node, select, subgraph,
)


class Message(BaseModel):
    data: str


class Report(BaseModel):
    items: list[Message]
    indices: list[int]


@subgraph
def process() -> Export:
    value = node.transform(
        "copy",
        inputs=[Input("row", PARAMS)],
        op=Project([Copy("data", "row.value")]),
        output_schema=Message,
    )
    return Export("result", value.output)


@graph(namespace="default", runtime=Runtime.LOCAL)
def summarize() -> None:
    source = node.state_filter(
        "fresh", items=select(PARAMS, "items"), state_key="seen"
    )
    batch = node.fan_out(
        "analysis", items=select(source.output, "items"), body=process,
        max_items=3, max_parallel=2, skip_failures=True, state_key="seen",
        include_indices=True, commit_on="run_success",
    )
    _summary = node.step(
        "summarize", inputs=[Input("batch", batch.output)], effect="read_only",
        output_schema=Report, sha256="REPORT_HASH",
    )
""".replace("REPORT_HASH", sha256(REPORT).hexdigest())


async def _saved(database: Database) -> list[str]:
    async with database.read_snapshot() as reader:
        entry = graph_state_entry.c.entry_key
        return list(await reader.scalars(select(entry).order_by(entry)))


@pytest.mark.asyncio
async def test_retry_after_missing_module_keeps_original_positions_and_state(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    clock = SystemClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential
    prepare_directory(storage_dir)
    module = storage_dir / "report.py"
    module.write_bytes(REPORT)
    service = LocalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    request = submission(storage_dir / "graph.py", SOURCE, "summarize")
    first: JsonObject = {"id": "x", "value": "first"}
    last: JsonObject = {"id": "z", "value": "last"}
    partial: JsonObject = {"items": [first, {"id": "y"}, last]}
    complete: JsonObject = {"items": [first, {"id": "y", "value": "fixed"}, last]}

    async with (
        running_app(service.application(preparer)) as url,
        worker(service),
        KoraClient(url, issued.cli_credential) as client,
    ):
        version = (await client.deploy("default", request)).response.graph_version_id
        failed = await start_run(client, "summarize", "missing", partial, fails=True)
        after_failure = await _saved(database)
        async with database.read_snapshot() as reader:
            item = fan_out_item.c
            attempts = list(
                await reader.scalars(
                    select(item.status)
                    .where(item.run_id == failed[4:])
                    .order_by(item.item_index)
                )
            )
        installed = await kora(
            ["extensions", "install", version, "summarize", str(module), "--json"],
            {"KORA_STATE_DIR": str(storage_dir)},
        )
        retry = await start_run(client, "summarize", "retry", partial)
        report = (await client.get_run_result("default", retry)).response.output
        after_retry = await _saved(database)
        repair = await start_run(client, "summarize", "repair", complete)
        fixed = (await client.get_run_result("default", repair)).response.output
        after_repair = await _saved(database)
        empty = await start_run(client, "summarize", "empty", complete)
        nothing = (await client.get_run_result("default", empty)).response.output
        original = (await client.get_run_result("default", retry)).response.output

    assert attempts == ["succeeded", "failed", "succeeded"]
    assert after_failure == []
    assert installed.code == 0
    assert report == {"items": [{"data": "first"}, {"data": "last"}], "indices": [0, 2]}
    assert after_retry == ["x", "z"]
    assert fixed == {"items": [{"data": "fixed"}], "indices": [0]}
    assert after_repair == ["x", "y", "z"]
    assert nothing == {"items": [], "indices": []}
    assert original == report


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_deferred_marks_across_worker_restart(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer, cancel: bool
) -> None:
    flow = Workflow(
        storage_dir,
        api_capture,
        preparer,
        {
            "seed": [{"items": [{"id": "a"}, {"id": "b"}]}],
            "inspect": [{"id": "a"}, {"id": "b"}],
        },
    )
    source = MAPPED.replace(
        'state_key="processed",',
        'state_key="processed", commit_on="run_success", include_indices=True,',
    )

    async with flow.serve(source, stop_after="mapped__item0") as (client, database):
        await flow.until("mapped__item0")
        intermediate = await _saved(database)
        if cancel:
            preview = (
                await client.preview_run_cancellation("default", flow.run_id)
            ).response
            await client.cancel_run(
                "default", flow.run_id, CancelRunRequest(revision=preview.revision)
            )
    async with flow.serve() as (client, database):
        states = await flow.finished(database)
        final = await _saved(database)
        async with database.read_snapshot() as reader:
            status = await reader.scalar(
                select(run.c.status).where(run.c.id == flow.run_id[4:])
            )
        output = (
            None
            if cancel
            else (await client.get_run_result("default", flow.run_id)).response.output
        )

    assert intermediate == []
    assert states["mapped__item0"] == ("succeeded", 1)
    if cancel:
        assert status == "cancelled"
        assert final == []
        assert len(flow.turns) == 2
    else:
        assert status == "succeeded"
        assert final == ["a", "b"]
        assert states["mapped__item1"] == ("succeeded", 1)
        assert len(flow.turns) == 3
        assert output == {"items": [{"id": "a"}, {"id": "b"}], "indices": [0, 1]}


AFTER_RETRY = """from pydantic import BaseModel
from kora.graph import (
    FAIL_ATTEMPT, PARAMS, Export, Harness, Input, Runtime, branch, graph, node, select,
    subgraph,
)


class Row(BaseModel):
    id: str


class Batch(BaseModel):
    items: list[Row]


@subgraph
def choose() -> Export:
    ready = node.agent(
        "ready", harness=Harness.CODEX, prompt="ready",
        inputs=[Input("data", PARAMS)], output_schema=Batch,
    )
    accept = node.agent(
        "accept", harness=Harness.CODEX, prompt="accept",
        inputs=[Input("chosen", ready.summary)], output_schema=Batch,
    )
    branch(
        "gate", inputs=[Input("chosen", ready.summary)],
        when="size(inputs.chosen.items) > 0", then=accept, otherwise=FAIL_ATTEMPT,
    )
    return Export("result", accept.summary)


@subgraph
def read() -> Export:
    item = node.agent(
        "read", harness=Harness.CODEX, prompt="inspect",
        inputs=[Input("row", PARAMS)], output_schema=Row,
    )
    return Export("result", item.summary)


@graph(namespace="default", runtime=Runtime.LOCAL)
def workflow() -> None:
    picked = node.subgraph("picked", body=choose, max_attempts=2)
    mapped = node.fan_out(
        "mapped", items=select(picked.result, "items"), body=read, max_items=2,
        state_key="processed",
    )
"""


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])
async def test_mapped_collection_after_retrying_subgraph(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    deferred: bool,
) -> None:
    batch: JsonObject = {"items": [{"id": "one"}]}
    flow = Workflow(
        storage_dir,
        api_capture,
        preparer,
        {
            "ready": [{"items": []}, batch],
            "accept": [batch],
            "inspect": [{"id": "one"}],
        },
    )
    graph = AFTER_RETRY
    if deferred:
        graph = graph.replace(
            'state_key="processed",',
            'state_key="processed", commit_on="run_success", include_indices=True,',
        )
    expected: JsonObject = {"items": [{"id": "one"}]}
    if deferred:
        expected["indices"] = [0]

    async with flow.serve(graph) as (client, database):
        states = await flow.finished(database)
        marks = await _saved(database)
        output = (
            (await client.get_run_result("default", flow.run_id)).response.output
            if states["mapped"][0] == "succeeded"
            else None
        )

    assert states["picked@2.accept"] == ("succeeded", 1)
    assert states["mapped__batch"] == ("succeeded", 1)
    assert states["mapped__item0"] == ("succeeded", 1)
    assert states["mapped__item1"] == ("skipped", 0)
    assert marks == ["one"]
    assert output == expected
