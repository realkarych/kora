import pytest
from sqlalchemy import select, update

from kora.api.graph_deployment_limits import IDENTITY
from kora.db.tables import graph_version, node_instance
from kora.engine.graph_version_identity import prepare_graph_version_identity
from kora.graph import CompileFindings, compile_graph
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.deployment_checks import DeploymentSelection, check_deployment_document
from kora.ir.document import GraphDocument
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObject, JsonValue
from kora.ir.personal_dag import builtin_config, dag_issue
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
from tests.api.test_fan_out_supplied_routes import ROUTED
from tests.api.test_personal_publication import submission
from tests.engine.graph_output_cases import child

__all__ = ["api_capture", "preparer", "scenario", "storage_dir"]

PERSONAL = DeploymentSelection("codex", UNENFORCED, personal=True)
SCORE_PATH = ("score", "inputs", "v", "path")

WORKFLOW = """
    seed = node.transform(
        "seed", inputs=[Input("p", PARAMS)],
        op=Project([
            Copy("value", "p.value"),
            Copy("text", "p.text"),
            Constant("count", 7),
        ]),
        output_schema=Schema(
            type=JsonType.OBJECT, required=["text", "value"],
            properties=[
                Property("text", Schema(type=JsonType.STRING)),
                Property("count", Schema(type=JsonType.INTEGER)),
                Property("value", Schema(
                    any_of=[Schema(type=JsonType.NUMBER), Schema(type=JsonType.NULL)]
                )),
            ],
        ),
    )
    score = node.transform(
        "score", inputs=[Input("v", select(seed.output, "value"))],
        op=Project([Copy("score", "v")]), output_schema=Score,
    )
    note = node.transform(
        "note", inputs=[Input("s", seed.output)],
        op=Project([Copy("text", "s.text")]), output_schema=Note,
    )
    branch("route", inputs=[Input("s", seed.output)], when="inputs.s.text == 'score'",
        then=score, otherwise=note)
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


async def historical_projection(
    scenario: Scenario, path: tuple[str, ...], value: JsonValue
) -> GraphDocument:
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
        child(ir, "graph", "nodes", *path[:-1])[path[-1]] = value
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
    body = WORKFLOW.replace(
        "Schema(type=JsonType.NUMBER)", "Schema(type=JsonType.STRING)"
    )
    params: JsonObject = {"text": "note", "value": "seven"}
    original = await scenario.execute(
        body.replace('select(seed.output, "value")', 'select(seed.output, "count")'),
        params,
        {},
    )
    document = await historical_projection(scenario, SCORE_PATH, "value")
    scenario.path.write_text(HEADER + body)
    client = scenario.client

    refused = compile_graph(scenario.path)
    checked = check_deployment_document(document, PERSONAL, DEFAULT_POLICY)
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
    body = WORKFLOW.replace(
        "Schema(type=JsonType.NUMBER)", "Schema(type=JsonType.STRING)"
    )
    params: JsonObject = {"text": route, "value": "seven"}
    await scenario.execute(
        body.replace('select(seed.output, "value")', 'select(seed.output, "count")'),
        params,
        {},
    )

    await historical_projection(scenario, SCORE_PATH, path)

    assert scenario.states["score"] == state
    await no_result(scenario.client, scenario.run_id, 503)


COALESCE = """
    search = node.agent(
        "search", harness=Harness.CODEX, prompt="search",
        inputs=[Input("data", PARAMS)], output_schema=Ids,
    )
    link = node.agent(
        "link", harness=Harness.CODEX, prompt="link",
        inputs=[Input("match", search.summary)], output_schema=Note,
    )
    review = node.agent(
        "review", harness=Harness.CODEX, prompt="review",
        inputs=[Input("match", search.summary)],
        output_schema=Schema(
            type=JsonType.OBJECT,
            properties=[
                Property("text", Schema(
                    any_of=[Schema(type=JsonType.INTEGER), Schema(type=JsonType.NULL)]
                )),
            ],
        ),
    )
    fallback = node.agent(
        "fallback", harness=Harness.CODEX, prompt="fallback",
        inputs=[Input("match", search.summary)], output_schema=Note,
    )
    branch("route", inputs=[Input("choice", search.summary)],
        when="size(inputs.choice.ids) == 1", then=link, otherwise=(review, fallback))
    audit = node.transform(
        "audit", trigger_rule=TriggerRule.NONE_FAILED_MIN_ONE_SUCCESS,
        inputs=[
            Input("a", optional(link.summary)),
            Input("b", optional(review.summary)),
        ],
        op=Project([Coalesce("text", ["a.text", "b.text"])]), output_schema=Note,
    )
"""


@pytest.mark.asyncio
async def test_replay_checks_only_the_present_nullable_coalesce_alternative(
    scenario: Scenario,
) -> None:
    answers: dict[str, JsonObject] = {
        "search": {"ids": ["A"]},
        "link": {"text": "linked"},
    }
    original = await scenario.execute(
        COALESCE.replace("optional(review.summary)", "optional(fallback.summary)"),
        {},
        answers,
    )
    document = await historical_projection(
        scenario, ("audit", "inputs", "b", "from"), "review"
    )
    scenario.path.write_text(HEADER + COALESCE)

    compiled = compile_graph(scenario.path)
    checked = check_deployment_document(document, PERSONAL, DEFAULT_POLICY)
    active = dag_issue(document.graph, replay_skipped=frozenset({"link"}))
    replay = (await scenario.client.get_run_result("default", scenario.run_id)).response

    assert scenario.states["review"] == "skipped"
    assert scenario.states["audit"] == "succeeded"
    assert original == replay.output == answers["link"]
    assert isinstance(compiled, CompileFindings)
    assert compiled.diagnostics.errors[0].code == "IR028"
    assert not checked.deployable
    assert active is not None
    assert active.name == "audit"
    assert "Projected field type" in active.message


@pytest.mark.asyncio
async def test_replay_accepts_unused_literal_for_a_nullable_output(
    scenario: Scenario,
) -> None:
    body = WORKFLOW.replace(
        'op=Project([Copy("score", "v")]), output_schema=Score,',
        """
        op=Project([Constant("score", "seven")]),
        output_schema=Schema(
            type=JsonType.OBJECT,
            properties=[
                Property("score", Schema(
                    any_of=[Schema(type=JsonType.INTEGER), Schema(type=JsonType.NULL)]
                )),
            ],
        ),
    """,
    )
    params: JsonObject = {"text": "note", "value": 7}
    original = await scenario.execute(
        body.replace('Constant("score", "seven")', 'Constant("score", 7)'), params, {}
    )
    config = builtin_config("project", ["v"], {"score": {"literal": "seven"}})
    document = await historical_projection(scenario, ("score", "config"), config)
    scenario.path.write_text(HEADER + body)

    compiled = compile_graph(scenario.path)
    checked = check_deployment_document(document, PERSONAL, DEFAULT_POLICY)
    active = dag_issue(document.graph, replay_skipped=frozenset({"note"}))
    replay = (await scenario.client.get_run_result("default", scenario.run_id)).response

    assert scenario.states["score"] == "skipped"
    assert original == replay.output == {"text": "note"}
    assert isinstance(compiled, CompileFindings)
    assert compiled.diagnostics.errors[0].code == "IR028"
    assert not checked.deployable
    assert active is not None
    assert active.name == "score"
    assert "Projected field type" in active.message


@pytest.mark.asyncio
async def test_projection_on_skipped_collector_retains_batch_branch_control(
    scenario: Scenario,
) -> None:
    request = submission(
        scenario.path, ROUTED.replace("def batch():", "def workflow():"), "workflow"
    )
    client = scenario.client
    version = (await client.deploy("default", request)).response.graph_version_id
    params: JsonObject = {"items": [{"id": "one"}], "run": False, "collect": True}
    original = await scenario.run_version(version, params, {})
    document = await historical_projection(
        scenario, ("analysis", "inputs", "batch", "path"), "item0"
    )

    checked = check_deployment_document(document, PERSONAL, DEFAULT_POLICY)
    replay = (await client.get_run_result("default", scenario.run_id)).response
    async with scenario.database.transaction() as writer:
        await writer.execute(
            update(node_instance)
            .where(
                node_instance.c.run_id == scenario.run_id[4:],
                node_instance.c.node_path == "gate",
            )
            .values(branch_selection=["analysis"])
        )

    assert scenario.states["analysis__batch"] == "skipped"
    assert scenario.states["analysis"] == "skipped"
    assert original == replay.output == {"items": []}
    assert not checked.deployable
    await no_result(client, scenario.run_id, 503)
