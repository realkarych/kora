import pytest
from sqlalchemy import select, update

from kora.api.graph_deployment_limits import IDENTITY
from kora.db.tables import graph_version, node_instance
from kora.dsl import CompileFindings, compile_graph
from kora.engine.graph_version_identity import prepare_graph_version_identity
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.deployment_checks import DeploymentSelection, check_deployment_document
from kora.ir.document import GraphDocument
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObject
from tests.api.deployment_cases import DEFAULT_POLICY
from tests.api.personal_dag_support import (
    HEADER,
    Scenario,
    api_capture,
    preparer,
    scenario,
    storage_dir,
)
from tests.api.test_compare_matches import no_result
from tests.engine.graph_output_cases import child

__all__ = ["api_capture", "preparer", "scenario", "storage_dir"]

WORKFLOW = """
    seed = node.transform(
        "seed", op="project", inputs={"p":"$params"},
        spec={"value":"p.value", "text":"p.text", "count":{"literal":7}},
        output_schema={
            "type":"object", "required":["text","value"],
            "properties":{
                "text":{"type":"string"}, "count":{"type":"integer"},
                "value":{"anyOf":[{"type":"number"},{"type":"null"}]},
            },
        },
    )
    branch("route", inputs={"s":seed.output}, when="inputs.s.text == 'score'",
        then=score, otherwise=note)
    score = node.transform(
        "score", op="project", inputs={"v":select(seed.output, "value")},
        spec={"score":"v"}, output_schema=Score,
    )
    note = node.transform(
        "note", op="project", inputs={"s":seed.output},
        spec={"text":"s.text"}, output_schema=Note,
    )
"""


@pytest.mark.asyncio
async def test_nullable_number_to_integer_validates_the_published_value(
    scenario: Scenario,
) -> None:
    whole: JsonObject = {"text": "score", "value": 7}
    fraction: JsonObject = {"text": "score", "value": 7.5}

    output = await scenario.execute(WORKFLOW, whole, {})
    await scenario.execute(WORKFLOW, fraction, {}, fails=True)

    assert output == {"score": 7}
    assert scenario.states["score"] == "failed"


async def historical_projection(scenario: Scenario, path: str) -> GraphDocument:
    version = graph_version.c
    async with scenario.database.transaction() as writer:
        row = (
            await writer.execute(
                select(version.ir, version.execution_contract).where(
                    version.id == scenario.version[3:]
                )
            )
        ).one()
        ir = ObjectReader(row.ir).object()
        contract = ObjectReader(row.execution_contract).object()
        child(ir, "graph", "nodes", "score", "inputs", "v")["path"] = path
        historical = prepare_graph_version_identity(ir, contract, limits=IDENTITY)
        assert historical.values.execution_contract == row.execution_contract
        await writer.execute(
            update(graph_version)
            .where(version.id == scenario.version[3:])
            .values(
                ir=historical.values.ir,
                ir_digest=historical.digests.ir_digest,
                deployment_digest=historical.digests.deployment_digest,
            )
        )
    return GraphDocument.model_validate(ir)


@pytest.mark.asyncio
async def test_prior_skipped_disjoint_projection_replays_only_with_verified_route(
    scenario: Scenario,
) -> None:
    body = WORKFLOW.replace('"type":"number"', '"type":"string"')
    params: JsonObject = {"text": "note", "value": "seven"}
    original = await scenario.execute(
        body.replace('select(seed.output, "value")', 'select(seed.output, "count")'),
        params,
        {},
    )
    document = await historical_projection(scenario, "value")
    scenario.path.write_text(HEADER + body)
    personal = DeploymentSelection("codex", UNENFORCED, personal=True)
    client = scenario.client

    refused = compile_graph(scenario.path)
    checked = check_deployment_document(document, personal, DEFAULT_POLICY)
    replay = (await client.get_run_result("default", scenario.run_id)).response
    async with scenario.database.transaction() as writer:
        await writer.execute(
            update(node_instance)
            .where(
                node_instance.c.run_id == scenario.run_id[4:],
                node_instance.c.node_path == "route",
            )
            .values(branch_selection=["score"])
        )

    assert scenario.states["score"] == "skipped"
    assert original == replay.output == {"text": "note"}
    assert isinstance(refused, CompileFindings)
    assert not checked.deployable
    assert any(
        error.node == "score" and error.code == "IR028"
        for error in checked.diagnostics.errors
    )
    await no_result(client, scenario.run_id, 503)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "path", "state"),
    [("note", "text", "skipped"), ("score", "value", "succeeded")],
)
async def test_replay_rejects_direct_mismatch_or_executed_disjoint_projection(
    scenario: Scenario, route: str, path: str, state: str
) -> None:
    body = WORKFLOW.replace('"type":"number"', '"type":"string"')
    params: JsonObject = {"text": route, "value": "seven"}
    await scenario.execute(
        body.replace('select(seed.output, "value")', 'select(seed.output, "count")'),
        params,
        {},
    )

    await historical_projection(scenario, path)

    assert scenario.states["score"] == state
    await no_result(scenario.client, scenario.run_id, 503)
