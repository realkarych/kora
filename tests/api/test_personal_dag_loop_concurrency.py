import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import select

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.connection import Database, Lifecycle
from kora.db.tables import attempt, attempt_dispatcher, event, node_instance
from kora.ir.json import JsonObject
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_wave2_support import LOOP, SINGLE_RETRY, Workflow
from tests.api.test_report_scenario import RecordedPair, RecordedPairStopped
from tests.support.ci_progress import progress
from tests.support.databases import sqlite_settings

__all__ = ["api_capture", "preparer", "storage_dir"]

BODY = (
    LOOP.split("    seed =")[0]
    + """
    check = node.agent(
        "check", harness=Harness.CODEX, prompt="check",
        inputs=[Input("data", PARAMS)], output_schema=Check,
    )
"""
)
SIDE = """
    side = node.agent(
        "side", harness=Harness.CODEX, prompt="side",
        inputs=[Input("data", PARAMS)], output_schema=Note,
    )
"""
EXIT = """
    accept = node.transform(
        "accept", inputs=[Input("data", side.summary)],
        op=Project([Copy("text", "data.text")]), output_schema=Note,
    )
    branch(
        "gate", inputs=[Input("check", check.summary)], when="inputs.check.ok",
        then=accept, otherwise=FAIL_ATTEMPT,
    )
    return Export("result", accept.output)


@graph(namespace="default", runtime=Runtime.LOCAL)
def workflow():
    refined = node.subgraph("refine", body=refine_body, max_attempts=2)
"""


class Parallel(Workflow):
    def answer(self, prompt: str) -> tuple[str, tuple[str, int] | None]:
        progress.mark("worker-turn")
        name = prompt.splitlines()[0]
        answer: JsonObject = self.answers[name].pop(0)
        directory = self.root / name
        barrier = None if (directory / "release").exists() else (str(directory), 2)
        return json.dumps(answer), barrier

    async def reject(self, database: Database, path: str, status: str) -> None:
        check = self.root / "check" / "release"
        side = self.root / "side" / "release"
        try:
            try:
                progress.mark("await-progress")
                while not (any(side.parent.iterdir()) and any(check.parent.iterdir())):
                    await asyncio.sleep(0.01)
            finally:
                check.touch()
            progress.mark("read-snapshot")
            while True:
                async with database.read_transaction() as reader:
                    state = await reader.scalar(
                        select(node_instance.c.status).where(
                            node_instance.c.run_id == self.run_id[4:],
                            node_instance.c.node_path == path,
                        )
                    )
                if state == status:
                    break
                await asyncio.sleep(0.05)
        finally:
            side.touch()


@pytest.mark.asyncio
async def test_dispatched_sibling_releases_capacity_before_next_iteration(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    (storage_dir / "side").mkdir()
    (storage_dir / "check").mkdir()
    flow = Parallel(
        storage_dir,
        api_capture,
        preparer,
        {
            "check": [{"ok": False}, {"ok": True}],
            "side": [{"text": "rejected"}, {"text": "accepted"}],
        },
        slots=2,
    )
    source = BODY + SIDE + EXIT
    sibling = "refine@1.side"

    async with flow.serve(source) as (client, database):
        await flow.reject(database, sibling, "cancelled")
        progress.mark("report")
        await flow.until(sibling)
        progress.mark("await-progress")
        states = await flow.finished(database)
        progress.mark("read-snapshot")
        if states.get("refine") != ("succeeded", 0):
            async with database.read_transaction() as reader:
                failures = await reader.execute(
                    select(
                        node_instance.c.node_path,
                        attempt.c.error_class,
                        event.c.payload["reason"].as_string(),
                    )
                    .select_from(event)
                    .join(node_instance)
                    .outerjoin(attempt, attempt.c.id == event.c.attempt_id)
                    .where(
                        event.c.run_id == flow.run_id[4:],
                        event.c.kind == "node.failed",
                    )
                    .order_by(node_instance.c.node_path)
                )
            statuses = {path: state for path, (state, _) in states.items()}
            raise AssertionError(
                f"{statuses=}, failed nodes (path, error class, reason) "
                f"{failures.all()}"
            )
        result = (await client.get_run_result("default", flow.run_id)).response
        async with database.read_transaction() as reader:
            closed = (
                await reader.execute(
                    select(
                        attempt.c.status,
                        attempt.c.execution_state,
                        attempt.c.recovery_required,
                        attempt.c.current_dispatcher_open,
                        attempt.c.lease_owner,
                    )
                    .join(node_instance)
                    .where(node_instance.c.node_path == sibling)
                )
            ).one()
            outstanding = await reader.scalar(
                select(attempt_dispatcher.c.id).where(
                    attempt_dispatcher.c.closed_at.is_(None)
                )
            )

    assert tuple(closed) == ("cancelled", "stopped", False, False, None)
    assert states[sibling] == ("cancelled", 1)
    assert states["refine@2.side"] == ("succeeded", 1)
    assert states["refine@2.check"] == ("succeeded", 1)
    assert states["refine"] == ("succeeded", 0)
    assert result.output == {"text": "accepted"}
    assert outstanding is None


@pytest.mark.asyncio
async def test_exhausted_loop_allows_independent_agent_to_publish(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    (storage_dir / "side").mkdir()
    (storage_dir / "check").mkdir()
    flow = Parallel(
        storage_dir,
        api_capture,
        preparer,
        {
            "check": [{"ok": False}],
            "side": [{"text": "independent"}],
        },
        slots=2,
    )
    source = (
        BODY
        + EXIT.replace("side.summary", "PARAMS").replace(
            "max_attempts=2", "max_attempts=1"
        )
        + SIDE
    )

    async with flow.serve(source) as (client, database):
        await flow.reject(database, "refine", "failed")
        progress.mark("report")
        await flow.until("side")
        progress.mark("await-progress")
        states = await flow.finished(database)
        progress.mark("read-snapshot")
        versions = (
            await client.list_run_artifacts("default", flow.run_id)
        ).response.items
        details = await flow.conflict(client)

    assert states["side"] == ("succeeded", 1)
    assert states["refine"] == ("failed", 0)
    assert [item.node_path for item in versions if item.node_path == "side"] == [
        "side",
        "side",
    ]
    assert details["failure_reason"] == "attempt_failed"


@pytest.mark.asyncio
async def test_stopping_a_lone_claim_refuses_the_incomplete_pair_and_joins(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    flow = Workflow(storage_dir, api_capture, preparer, {"b": [{"text": "B"}]}, slots=2)
    pair = RecordedPair()
    database = None
    before = asyncio.all_tasks()

    with pytest.RaisesGroup(RecordedPairStopped, flatten_subgroups=True):
        async with flow.serve(SINGLE_RETRY, pair=pair) as (_, database):
            await pair.first_claim.wait()
            assert pair.claimed.n_waiting == 1

    assert asyncio.all_tasks() <= before
    assert pair.claimed.n_waiting == 0
    assert not pair.first_turn.is_set()
    assert not flow.turns
    assert not flow.claims
    assert database is not None
    assert database.units_in_flight() == 0
    assert database.lifecycle is Lifecycle.CLOSED


@pytest.mark.asyncio
async def test_stop_interrupts_a_pair_waiting_for_a_fresh_first_turn() -> None:
    pair = RecordedPair()
    pair.first_turn.set()
    stop = asyncio.Event()
    before = asyncio.all_tasks()

    async def first_agent() -> None:
        await pair.join(stop)
        stop.set()

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        first = tasks.create_task(first_agent())
        await pair.first_claim.wait()
        with pytest.raises(RecordedPairStopped):
            await pair.join(stop)

    assert first.done()
    assert stop.is_set()
    assert not pair.first_turn.is_set()
    assert pair.claimed.n_waiting == 0
    assert asyncio.all_tasks() <= before


@pytest.mark.asyncio
async def test_cancelling_rejection_releases_both_markers(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    check = storage_dir / "check"
    side = storage_dir / "side"
    check.mkdir()
    side.mkdir()
    flow = Parallel(storage_dir, api_capture, preparer, {}, slots=2)
    database = Database(sqlite_settings(storage_dir / "kora.db"))

    try:
        task = asyncio.create_task(flow.reject(database, "refine@1.side", "cancelled"))
        asyncio.get_running_loop().call_soon(task.cancel)
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        await database.close()

    assert (check / "release").is_file()
    assert (side / "release").is_file()
