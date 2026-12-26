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
async def test_g39_three_way_intersection_and_audit(scenario: Scenario) -> None:
    body = """
    order = node.agent(
        "order",
        harness=Harness.CODEX,
        prompt="order",
        inputs=[Input("rows", PARAMS)],
        output_schema=Ids,
    )
    amount = node.agent(
        "amount",
        harness=Harness.CODEX,
        prompt="amount",
        inputs=[Input("rows", PARAMS)],
        output_schema=Ids,
    )
    card = node.agent(
        "card",
        harness=Harness.CODEX,
        prompt="card",
        inputs=[Input("rows", PARAMS)],
        output_schema=Ids,
    )
    merge = node.transform(
        "merge",
        inputs=[
            Input("order", select(order.summary, "ids")),
            Input("amount", select(amount.summary, "ids")),
            Input("card", select(card.summary, "ids")),
        ],
        op=Merge(mode=MergeMode.INTERSECT, field="ids"),
        outputs=[StructuredOutput("merged")],
        output_schema=Ids,
    )
    audit = node.agent(
        "audit",
        harness=Harness.CODEX,
        prompt="audit",
        inputs=[Input("checked", merge.port)],
        output_schema=Ids,
    )
    report = node.command(
        "report",
        inputs=[Input("audit", audit.summary)],
        op=Project([Copy("ids", "audit.ids")]),
        output_schema=Ids,
    )
    """
    answers: dict[str, JsonObject] = {
        "order": {"ids": ["A", "B"]},
        "amount": {"ids": ["B", "C"]},
        "card": {"ids": ["B", "D"]},
        "audit": {"ids": ["B"]},
    }
    version = await scenario.deploy(body)

    result = await scenario.run_version(version, {}, answers)
    checked = scenario.prompts["audit"]
    empty = await scenario.run_version(
        version, {}, {**answers, "card": {"ids": []}, "audit": {"ids": []}}
    )
    empty_checked = scenario.prompts["audit"]
    await scenario.run_version(version, {}, {**answers, "card": {}}, fails=True)

    assert result == {"ids": ["B"]}
    assert checked == {"checked": result}
    assert empty == {"ids": []}
    assert empty_checked == {"checked": empty}
    assert scenario.states["merge"] == scenario.states["report"] == "upstream_failed"
