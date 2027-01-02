import json
from pathlib import Path

import pytest
from sqlalchemy import select

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import fan_out_item, graph_state_entry, run
from kora.ir.json import JsonObject, parse_json_object
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_wave2_support import Workflow
from tests.api.test_mapped_run_state import AFTER_RETRY

__all__ = ["api_capture", "preparer", "storage_dir"]


BODIES = AFTER_RETRY.partition("@graph(")[0]

WORKFLOW = """@graph(namespace="default", runtime=Runtime.LOCAL)
def workflow() -> None:
    picked = node.subgraph("picked", body=choose, max_attempts=2)
"""

SOURCE = """\
    source = node.agent(
        "source", harness=Harness.CODEX, prompt="source",
        inputs=[Input("data", PARAMS)], output_schema=Batch,
    )
"""

PARTIAL = """\
    mapped = node.fan_out(
        "mapped", items=select(source.summary, "items"), body=read,
        max_items=5, max_parallel=1, skip_failures=True, include_indices=True,
        state_key="processed", commit_on="run_success",
    )
"""

REVIEW = """@subgraph
def review() -> Export:
    item = node.agent(
        "review", harness=Harness.CODEX, prompt="review",
        inputs=[Input("row", PARAMS)], output_schema=Row,
    )
    return Export("result", item.summary)


"""

CONSUMERS = """\
    reads = node.fan_out(
        "reads", items=select({producer}, "items"), body=read, max_items=1,
        state_key="read", commit_on="item_success",
    )
    reviews = node.fan_out(
        "reviews", items=select({producer}, "items"), body=review, max_items=1,
        state_key="reviewed", commit_on="run_success",
    )
    joined = node.agent(
        "joined", harness=Harness.CODEX, prompt="join",
        inputs=[Input("reads", reads.output), Input("reviews", reviews.output)],
        output_schema=Row,
    )
"""


def _inputs(flow: Workflow, prompt: str) -> list[JsonObject]:
    return [
        parse_json_object(json.loads(turn.rsplit("\n", 1)[-1]))
        for turn in flow.turns
        if turn.startswith(prompt + "\n")
    ]


async def _marks(database: Database) -> list[tuple[str, str]]:
    entry = graph_state_entry.c
    async with database.read_snapshot() as reader:
        return [
            (row.state_key, row.entry_key)
            for row in await reader.execute(
                select(entry.state_key, entry.entry_key).order_by(
                    entry.state_key, entry.entry_key
                )
            )
        ]


async def _items(database: Database) -> list[tuple[str, str, str, int]]:
    item = fan_out_item.c
    async with database.read_snapshot() as reader:
        return [
            (row.state_key, row.entry_key, row.status, row.attempts)
            for row in await reader.execute(
                select(
                    item.state_key, item.entry_key, item.status, item.attempts
                ).order_by(item.state_key, item.item_index)
            )
        ]


@pytest.mark.asyncio
async def test_partial_collection_resumes_during_independent_retry(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    source = storage_dir / "source"
    retry = storage_dir / "retry"
    source.mkdir()
    retry.mkdir()

    class Interleaved(Workflow):
        def answer(self, prompt: str) -> tuple[str, tuple[str, int] | None]:
            answer, barrier = super().answer(prompt)
            if prompt.splitlines()[0] == "ready" and not self.answers["ready"]:
                (source / "release").touch()
                return answer, (str(retry), 2)
            return answer, barrier

    accepted: JsonObject = {"items": [{"id": "accepted"}]}
    flow = Interleaved(
        storage_dir,
        api_capture,
        preparer,
        {
            "ready": [{"items": []}, accepted],
            "accept": [accepted],
            "source": [{"items": [{"id": "a"}, {"id": "b"}, {"id": "c"}]}],
            "inspect": [{"id": "first"}, {}, {"id": "last"}],
        },
        slots=3,
        barrier=(str(source), 2),
        blocked="source",
    )
    graph = BODIES + WORKFLOW + SOURCE + PARTIAL
    unused = ("mapped__item3", "mapped__item4")

    async with flow.serve(graph, pause_at="inspect") as (_, database):
        try:
            await flow.until("mapped__item0")
        finally:
            (retry / "release").touch()
        await flow.until("picked@2.ready")
        initial = await _items(database)
        before = await _marks(database)
    async with flow.serve() as (client, database):
        states = await flow.finished(database)
        items = await _items(database)
        async with database.read_snapshot() as reader:
            prefix = fan_out_item.c.child_node_prefix
            unused_item = await reader.scalar(select(prefix).where(prefix.in_(unused)))
        after = await _marks(database)
        result = (await client.get_run_result("default", flow.run_id)).response

    assert initial == [
        ("processed", "a", "succeeded", 1),
        ("processed", "b", "pending", 0),
        ("processed", "c", "pending", 0),
    ]
    assert before == []
    assert states["picked@2.accept"] == ("succeeded", 1)
    assert all(states[path] == ("skipped", 0) for path in unused)
    assert unused_item is None
    assert [
        claim.node_path for claim in flow.claims if claim.node_path.startswith("mapped")
    ] == [
        "mapped__batch",
        "mapped__item0",
        "mapped__item1",
        "mapped__item2",
        "mapped",
    ]
    assert _inputs(flow, "inspect") == [
        {"row": {"id": "a"}},
        {"row": {"id": "b"}},
        {"row": {"id": "c"}},
    ]
    assert items == [
        ("processed", "a", "succeeded", 1),
        ("processed", "b", "failed", 1),
        ("processed", "c", "succeeded", 1),
    ]
    assert result.output == {
        "items": [{"id": "first"}, {"id": "last"}],
        "indices": [0, 2],
    }
    assert after == [("processed", "a"), ("processed", "c")]


@pytest.mark.asyncio
async def test_collectors_commit_independently_before_sibling_exhaustion(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    barrier = storage_dir / "ready"
    barrier.mkdir()
    flow = Workflow(
        storage_dir,
        api_capture,
        preparer,
        {
            "ready": [{"items": []}, {"items": []}],
            "source": [{"items": [{"id": "one"}]}],
            "inspect": [{"id": "inspected"}],
            "review": [{"id": "reviewed"}],
            "join": [{"id": "published"}],
        },
        slots=3,
        barrier=(str(barrier), 2),
        blocked="ready",
    )
    graph = (
        BODIES
        + REVIEW
        + WORKFLOW
        + SOURCE
        + CONSUMERS.format(producer="source.summary")
    )

    async with flow.serve(graph) as (client, database):
        try:
            await flow.until("joined")
            before = await _marks(database)
            async with database.read_snapshot() as reader:
                status = await reader.scalar(select(run.c.status))
        finally:
            (barrier / "release").touch()
        states = await flow.finished(database)
        items = await _items(database)
        after = await _marks(database)
        details = await flow.conflict(client)

    assert status == "running"
    assert states["reads"] == states["reviews"] == states["joined"] == ("succeeded", 1)
    assert states["picked@2.ready"] == ("succeeded", 1)
    assert states["picked"] == ("failed", 0)
    assert details["failure_reason"] == "attempt_failed"
    assert items == [
        ("read", "one", "succeeded", 1),
        ("reviewed", "one", "succeeded", 1),
    ]
    assert before == after == [("read", "one")]


@pytest.mark.asyncio
async def test_failed_join_preserves_only_immediate_marks_from_retried_export(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    flow = Workflow(
        storage_dir,
        api_capture,
        preparer,
        {
            "ready": [{"items": []}, {"items": [{"id": "candidate"}]}],
            "accept": [{"items": [{"id": "accepted"}]}],
            "inspect": [{"id": "inspected"}],
            "review": [{"id": "reviewed"}],
            "join": [{}],
        },
    )
    graph = BODIES + REVIEW + WORKFLOW + CONSUMERS.format(producer="picked.result")

    async with flow.serve(graph) as (client, database):
        states = await flow.finished(database)
        items = await _items(database)
        marks = await _marks(database)
        details = await flow.conflict(client)

    assert states["picked@2.accept"] == ("succeeded", 1)
    assert states["reads__batch"] == states["reviews__batch"] == ("succeeded", 1)
    assert states["reads"] == states["reviews"] == ("succeeded", 1)
    assert states["joined"] == ("failed", 1)
    assert details["failure_reason"] == "artifact_invalid"
    assert items == [
        ("read", "accepted", "succeeded", 1),
        ("reviewed", "accepted", "succeeded", 1),
    ]
    assert (
        _inputs(flow, "inspect")
        == _inputs(flow, "review")
        == [{"row": {"id": "accepted"}}]
    )
    assert _inputs(flow, "join") == [
        {
            "reads": {"items": [{"id": "inspected"}]},
            "reviews": {"items": [{"id": "reviewed"}]},
        }
    ]
    assert marks == [("read", "accepted")]
