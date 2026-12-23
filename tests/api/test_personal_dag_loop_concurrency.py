import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import select

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import attempt, attempt_dispatcher, node_instance
from kora.ir.json import JsonObject
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_wave2_support import LOOP, Workflow

__all__ = ["api_capture", "preparer", "storage_dir"]

BODY = (
    LOOP.split("    seed =")[0]
    + """
    check = node.agent(
        "check", harness="codex", prompt="check",
        inputs={"data":"$params"},output_schema=Check,
    )
    branch("gate",inputs={"check":check.summary},when="inputs.check.ok",
        then=accept,otherwise="$fail_attempt")
"""
)
SIDE = """
    side = node.agent(
        "side", harness="codex", prompt="side",
        inputs={"data":"$params"},output_schema=Note,
    )
"""
EXIT = """
    accept = node.transform(
        "accept", op="project", inputs={"data":side.summary},
        spec={"text":"data.text"},output_schema=Note,
    )
    return {"result":accept.output}


@graph(namespace="default",runtime="local")
def workflow():
    refined = node.subgraph("refine",body=refine_body,max_attempts=2)
"""


class Parallel(Workflow):
    def answer(self, prompt: str) -> tuple[str, tuple[str, int] | None]:
        name = prompt.splitlines()[0]
        answer: JsonObject = self.answers[name].pop(0)
        directory = self.root / name
        barrier = None if (directory / "release").exists() else (str(directory), 2)
        return json.dumps(answer), barrier

    async def reject(self, database: Database, path: str, status: str) -> None:
        while not all(any((self.root / name).iterdir()) for name in ("side", "check")):
            await asyncio.sleep(0.01)
        (self.root / "check" / "release").touch()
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
        (self.root / "side" / "release").touch()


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
        await flow.until(sibling)
        states = await flow.finished(database)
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
        + EXIT.replace("side.summary", '"$params"').replace(
            "max_attempts=2", "max_attempts=1"
        )
        + SIDE
    )

    async with flow.serve(source) as (client, database):
        await flow.reject(database, "refine", "failed")
        await flow.until("side")
        states = await flow.finished(database)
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
