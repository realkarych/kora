import pytest

from kora.ir.json import JsonObject
from tests.api.personal_dag_support import (
    Scenario,
    api_capture,
    preparer,
    scenario,
    storage_dir,
)

__all__ = ["api_capture", "preparer", "scenario", "storage_dir"]


@pytest.mark.asyncio
async def test_projection_distinguishes_null_missing_and_invalid_schema(
    scenario: Scenario,
) -> None:
    body = """
    copy = node.command(
        "copy",
        inputs=[Input("source", select(PARAMS, "entry.value"))],
        op=Project([Copy("text", "source")]),
        output_schema=Schema(type=JsonType.OBJECT),
    )
    """
    strict = body.replace("Schema(type=JsonType.OBJECT)", "Note")
    explicit: JsonObject = {"entry": {"value": None}}
    version = await scenario.deploy(body)

    result = await scenario.run_version(version, explicit, {})
    await scenario.run_version(version, {"entry": {}}, {}, fails=True)
    missing = scenario.states
    await scenario.execute(strict, explicit, {}, fails=True)

    assert result == {"text": None}
    assert missing == scenario.states == {"copy": "failed"}


@pytest.mark.asyncio
async def test_literal_projection_respects_tuple_prefix_and_tail(
    scenario: Scenario,
) -> None:
    body = """
    pair = node.transform(
        "pair", inputs=[Input("source", PARAMS)],
        op=Project([Constant("values", ["good", 3])]),
        output_schema=Schema(
            type=JsonType.OBJECT, required=["values"], additional_properties=False,
            properties=[
                Property("values", Schema(
                    type=JsonType.ARRAY, prefix_items=[Schema(type=JsonType.STRING)],
                    items=Schema(type=JsonType.INTEGER),
                )),
            ],
        ),
    )
    """

    result = await scenario.execute(body, {}, {})

    assert result == {"values": ["good", 3]}


@pytest.mark.asyncio
@pytest.mark.parametrize("sibling", [False, True])
async def test_transform_branch_preserves_cel_limit_reason_and_topology_ports(
    scenario: Scenario,
    sibling: bool,
) -> None:
    body = """
    seed = node.transform(
        "seed", inputs=[Input("p", PARAMS)],
        op=Project([Copy("ids", "p.ids")]), output_schema=Ids,
    )
    single = node.transform(
        "single", inputs=[Input("x", seed.output)],
        op=Project([Copy("ids", "x.ids")]), output_schema=Ids,
    )
    empty = node.transform(
        "empty", inputs=[Input("x", seed.output)],
        op=Project([Copy("ids", "x.ids")]), output_schema=Ids,
    )
    many = node.transform(
        "many", inputs=[Input("x", seed.output)],
        op=Project([Copy("ids", "x.ids")]), output_schema=Ids,
    )
    branch(
        "route", inputs=[
            Input("source", seed.output),
            Input("values", select(seed.output, "ids")),
        ],
        cases=[
            Case(when="size(inputs.values) == 1", then=single),
            Case(when="size(inputs.source.ids) == 0", then=empty),
        ],
        default=many,
    )
    """
    expected = {
        "seed": "succeeded",
        "route": "failed",
        "single": "upstream_failed",
        "empty": "upstream_failed",
        "many": "upstream_failed",
    }
    if sibling:
        body += """
    archive = node.transform(
        "archive", inputs=[Input("x", seed.output)],
        op=Project([Copy("ids", "x.ids")]), output_schema=Ids,
    )
    """
        expected["archive"] = "succeeded"
    params: JsonObject = {"ids": ["A" for _ in range(257)]}

    await scenario.execute(body, params, {}, fails=True)
    history = (
        await scenario.client.list_run_events("default", scenario.run_id)
    ).response
    topology = (
        await scenario.client.get_graph_topology(
            "default", "workflow", graph_version=scenario.version
        )
    ).response

    assert [
        (item.kind, item.node_path, item.reason)
        for item in history.items
        if item.kind.endswith(".failed")
    ] == [
        ("run.failed", None, "cel_bound_exceeded"),
        ("node.failed", "route", "cel_bound_exceeded"),
    ]
    assert {edge.input for edge in topology.root.edges if edge.target == "route"} == {
        "source",
        "values",
    }
    assert all(
        edge.input is None for edge in topology.root.edges if edge.source == "route"
    )
    assert scenario.states == expected
