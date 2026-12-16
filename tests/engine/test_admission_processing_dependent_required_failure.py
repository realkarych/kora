from typing import cast

import pytest
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import attempt, node_instance
from kora.engine.admission_processing import AdmissionProcessingFailed
from kora.engine.attempt_admission import AttemptAdmissionState
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObject
from tests.api.deployment_cases import preparer, skeleton_ir
from tests.api.support import api_capture
from tests.db.closing import ConnectionLedger
from tests.engine.admission_processing_support import process, processor
from tests.engine.admission_snapshot_support import snapshot_case

__all__ = ["api_capture", "preparer"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "optional", [False, True, None], ids=["required", "optional", "control-only"]
)
async def test_failed_producer_cannot_supply_a_required_input(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    optional: bool | None,
) -> None:
    ir = skeleton_ir()
    nodes = cast(JsonObject, cast(JsonObject, ir["graph"])["nodes"])
    gate = cast(JsonObject, nodes["gate"])
    gate["trigger_rule"] = "all_done"
    if optional is not None:
        gate["inputs"] = {
            "session": {
                "from": "agent",
                "output": "session",
                "type": "AgentSession",
                "optional": optional,
            }
        }
    case = await snapshot_case(database, preparer, api_capture, ir=ir, node_path="gate")
    async with database.transaction() as writer:
        await writer.execute(
            update(node_instance)
            .where(
                node_instance.c.run_id == case.promotion.run_id,
                node_instance.c.node_path == "agent",
            )
            .values(status="failed")
        )
    owner = processor(database, case)
    before = await case.promotion.snapshot(database)
    ledger = ConnectionLedger(database)

    if optional is False:
        with pytest.raises(AdmissionProcessingFailed):
            await process(owner, case.node_id)
    else:
        assert await process(owner, case.node_id) is AttemptAdmissionState.QUEUED
    after = await case.promotion.snapshot(database)
    async with database.read_transaction() as reader:
        saved = await reader.scalar(select(attempt.c.input_bindings))

    if optional is False:
        assert saved is None
        assert before == after
    else:
        absent = {
            "name": "session",
            "source": {"kind": "absent"},
            "path": None,
            "relation": "consumed",
        }
        assert isinstance(saved, str)
        assert ObjectReader(saved).object() == {
            "version": 1,
            "inputs": [absent] if optional else [],
        }
        assert before != after
    assert next(node for node in after[1] if node["node_path"] == "agent") == next(
        node for node in before[1] if node["node_path"] == "agent"
    )
    assert ledger.outstanding == database.units_in_flight() == 0
