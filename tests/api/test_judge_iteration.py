import json
from pathlib import Path

import pytest
from sqlalchemy import update

from kora.api.application import create_application
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.judge_worker import JudgeInstallation
from kora.api.run_result_route import RunResultRoute
from kora.conformance.capture import Capture
from kora.db.identifiers import IdentifierGenerator
from kora.db.tables import attempt, node_instance
from kora.engine.agent_node_config import JudgePolicy
from kora.engine.attempt_inputs import prepare_attempt_inputs
from kora.models.run_result import RunResult
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.protocols.time import SystemClock
from kora.standalone.agent_artifacts import AgentArtifacts
from kora.standalone.agent_records import AgentRecords
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_wave2_support import LOOP, Workflow
from tests.api.run_read_support import authorization
from tests.api.support import RequestIds, client_for
from tests.api.test_judge_actions import RoutingPeer
from tests.api.test_judge_settings import change, settings
from tests.api.test_run_review import PATH
from tests.engine.test_agent_node_config import POLICY

__all__ = ["api_capture", "preparer", "storage_dir"]

REVIEWED_LOOP = LOOP.replace("Project, Runtime", "Project, Review, Runtime").replace(
    "runtime=Runtime.LOCAL)",
    """runtime=Runtime.LOCAL,
    review=Review(task="publication", step="publish", field="text",
        outcomes=["published", "hold"], refusals=["hold"], baseline="hold"))""",
)


@pytest.mark.asyncio
async def test_judge_receives_only_the_bound_successful_iteration_export(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    flow = Workflow(
        storage_dir,
        api_capture,
        preparer,
        {
            "seed": [{"text": "private-seed"}],
            "draft": [{"text": "private-rejected"}, {"text": "accepted"}],
            "check": [{"ok": False}, {"ok": True}],
            "publish": [{"text": "published"}],
        },
    )
    async with flow.serve(REVIEWED_LOOP) as (client, database):
        await flow.until("publish")
        await flow.finished(database)
        publish = flow.claims[-1]
        artifacts = (await client.list_run_artifacts("default", flow.run_id)).response
        versions = {
            item.node_path: item.id[4:]
            for item in artifacts.items
            if item.type_name == "StructuredOutput"
        }
        clock = SystemClock()
        records = AgentRecords(
            database,
            AgentArtifacts(database.settings.sqlite_path.parent / "artifacts"),
            clock,
            IdentifierGenerator(clock.now),
        )
        snapshots = {
            step: await records.read_step(publish.namespace_id, publish.run_id, step)
            for step in ("publish", "refine@2.accept")
        }
        assert all(snapshots.values())
        reads: set[str] = set()

        async def read_step(namespace: str, run: str, step: str) -> RunResult | None:
            assert (namespace, run) == (publish.namespace_id, publish.run_id)
            reads.add(step)
            return snapshots.get(step)

        async def substitute(exported: str, consumed: str) -> None:
            swapped = prepare_attempt_inputs({"note": {}}, {"note": consumed})
            async with database.transaction() as writer:
                await writer.execute(
                    update(node_instance)
                    .where(
                        node_instance.c.run_id == publish.run_id,
                        node_instance.c.node_path == "refine",
                    )
                    .values(consumed_versions={"result": exported})
                )
                await writer.execute(
                    update(attempt)
                    .where(attempt.c.id == publish.attempt_id)
                    .values(input_bindings=swapped.storage)
                )

        accepted = versions["refine@2.accept"]
        sibling = versions["refine@2.draft"]
        stale = versions["refine@1.draft"]
        policy = JudgePolicy(
            targets=POLICY.targets, sources=("step_input",), limits=POLICY.limits
        )
        peer = RoutingPeer(policy=policy)
        app = create_application(
            StaticTokenAuthenticator({}, database),
            api_capture.diagnostics,
            clock,
            RequestIds(),
            run_result=RunResultRoute(database, records.read, read_step),
            judge_installation=JudgeInstallation({publish.namespace_id: policy}, peer),
        )
        path = PATH.format(run=flow.run_id)
        assess = {"action": "assess", "task_id": "note", "expected": "published"}
        async with client_for(app) as http:
            http.headers.update(authorization(flow.credential))
            before = await settings(http, flow.run_id)
            enabled = await http.post(
                path, json=change(before.revision, inputs=True, output=False)
            )
            assert enabled.status_code == 200, enabled.text

            judged = await http.post(path, json={"key": "bound", "operation": assess})
            await substitute(accepted, sibling)
            swapped = await http.post(
                path, json={"key": "swapped", "operation": assess}
            )
            await substitute(stale, accepted)
            unbound = await http.post(
                path, json={"key": "unbound", "operation": assess}
            )
            await substitute(stale, stale)
            forged = await http.post(path, json={"key": "forged", "operation": assess})

    assert judged.status_code == 200, judged.text
    assert judged.json()["entry"]["assessment"]["judge"] == "supports", judged.text
    for rejected in (swapped, unbound, forged):
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["entry"]["assessment"]["check"] == "pass"
        assert rejected.json()["entry"]["assessment"]["judge"] == "unavailable"
    assert reads == {"publish", "refine@2.accept"}
    assert peer.inventories == 1
    [turn] = peer.turns
    [fact] = turn.request.facts
    assert fact.source == "step_input"
    assert json.loads(fact.excerpt) == {"inputs": {"note": {"text": "accepted"}}}
    assert fact.ref.attempt_id == "att_" + publish.attempt_id
    assert "private-" not in turn.request.model_dump_json()
    assert "published" not in turn.request.model_dump_json()
