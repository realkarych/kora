from pathlib import Path

import pytest
from sqlalchemy import select

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.routes import RouteName
from kora.conformance.capture import Capture
from kora.db.tables import artifact_version, node_instance
from kora.plugins.storage.content_files import content_path
from kora.protocols.storage_models import ContentRef
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_wave2_support import LOOP, Workflow
from tests.api.run_read_support import authorization
from tests.api.support import client_for
from tests.api.test_compare_matches import no_result

__all__ = ["api_capture", "preparer", "storage_dir"]


@pytest.mark.asyncio
async def test_loop_reuses_invariant_after_restart(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    flow = Workflow(
        storage_dir,
        api_capture,
        preparer,
        {
            "seed": [{"text": "seed"}],
            "draft": [{"text": "wrong"}, {"text": "correct"}],
            "check": [{"ok": False}, {"ok": True}],
            "publish": [{"text": "published"}],
        },
    )

    async with flow.serve(LOOP, stop_after="refine@1.check"):
        await flow.until("refine@1.check")
    async with flow.serve() as (client, database):
        states = await flow.finished(database)
        result = (await client.get_run_result("default", flow.run_id)).response
        cost = (await client.get_run_cost("default", flow.run_id)).response
        versions = (
            await client.list_run_artifacts("default", flow.run_id)
        ).response.items
        outputs = {
            item.node_path: item.id
            for item in versions
            if item.type_name == "StructuredOutput"
        }
        lineage = {
            name: (
                await client.get_artifact_lineage(
                    "default", outputs[name], direction="upstream"
                )
            ).response.items
            for name in ("refine@2.draft", "refine@2.accept", "publish")
        }
        async with database.read_transaction() as reader:
            pointers = {
                row.node_path: ContentRef.model_validate_json(row.storage_ref)
                for row in await reader.execute(
                    select(node_instance.c.node_path, artifact_version.c.storage_ref)
                    .join(
                        artifact_version,
                        artifact_version.c.node_instance_id == node_instance.c.id,
                    )
                    .where(artifact_version.c.type_name == "StructuredOutput")
                )
            }
        root = database.settings.sqlite_path.parent / "artifacts"
        stale = root.joinpath(*content_path(pointers["refine@1.draft"].address))
        current = root.joinpath(*content_path(pointers["refine@2.accept"].address))
        current.write_bytes(stale.read_bytes())
        await no_result(client, flow.run_id, 503)

    assert states["refine"] == ("succeeded", 0)
    assert "refine@2.seed" not in states
    assert result.output == {"text": "published"}
    assert cost.token_totals.input_tokens == 300
    assert len(result.usage) == 6
    assert states["refine@1.accept"] == ("cancelled", 0)
    assert states["refine@2.accept"] == ("succeeded", 1)
    assert [claim.node_path for claim in flow.claims] == [
        "refine@1.seed",
        "refine@1.draft",
        "refine@1.check",
        "refine@2.draft",
        "refine@2.check",
        "refine@2.accept",
        "publish",
    ]
    assert '"correct"' in flow.turns[-1]
    assert '"wrong"' not in flow.turns[-1]
    assert {
        name: [(edge.relation, edge.consumed_artifact_version_id) for edge in edges]
        for name, edges in lineage.items()
    } == {
        "refine@2.draft": [("reused_invariant", outputs["refine@1.seed"])],
        "refine@2.accept": [("consumed", outputs["refine@2.draft"])],
        "publish": [("consumed", outputs["refine@2.accept"])],
    }


@pytest.mark.asyncio
async def test_failed_recheck_exhausts_loop(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    flow = Workflow(
        storage_dir,
        api_capture,
        preparer,
        {
            "seed": [{"text": "seed"}],
            "draft": [{"text": "first"}, {"text": "second"}],
            "check": [{"ok": False}, {"ok": False}],
        },
    )

    async with flow.serve(LOOP) as (client, database):
        states = await flow.finished(database)
        details = await flow.conflict(client)
        events = (await client.list_run_events("default", flow.run_id)).response.items
        cost = (await client.get_run_cost("default", flow.run_id)).response
        async with client_for(flow.application) as raw:
            attempts = {
                step.node_path: await raw.get(
                    RouteName.ATTEMPT_TRACE.format(
                        ns="default",
                        run=flow.run_id,
                        attempt=step.attempts[0].attempt_id,
                    ),
                    params={"view": "prompt"},
                    headers=authorization(flow.credential),
                )
                for step in cost.nodes
                if step.node_path in ("refine@1.check", "refine@2.check")
            }
        async with database.read_transaction() as reader:
            stored = list(
                await reader.scalars(
                    select(node_instance.c.branch_selection).where(
                        node_instance.c.kind == "branch"
                    )
                )
            )

    assert states["refine"] == ("failed", 0)
    assert states["publish"] == ("upstream_failed", 0)
    assert details["failure_reason"] == "attempt_failed"
    assert stored == [[], []]
    for number, text in enumerate(("first", "second"), 1):
        page = attempts[f"refine@{number}.check"]
        assert page.status_code == 200
        assert page.json()["subgraph_attempt"] == number
        assert page.json()["resolved_inputs"] == {"draft": {"text": text}}
    assert [
        (event.node_path, event.selected_targets)
        for event in reversed(events)
        if event.kind == "branch.selected"
    ] == [
        ("refine@1.gate", ("$fail_attempt",)),
        ("refine@2.gate", ("$fail_attempt",)),
    ]
    assert [
        event.node_path for event in events if event.kind == "subgraph.exhausted"
    ] == ["refine"]
    assert len(flow.turns) == 5
    assert not any("@3." in name for name in states)
