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
        harness="codex",
        prompt="order",
        inputs={"rows": "$params"},
        output_schema=Ids,
    )
    amount = node.agent(
        "amount",
        harness="codex",
        prompt="amount",
        inputs={"rows": "$params"},
        output_schema=Ids,
    )
    card = node.agent(
        "card",
        harness="codex",
        prompt="card",
        inputs={"rows": "$params"},
        output_schema=Ids,
    )
    merge = node.transform(
        "merge",
        op="merge",
        inputs={
            "order": select(order.summary, "ids"),
            "amount": select(amount.summary, "ids"),
            "card": select(card.summary, "ids"),
        },
        spec={"mode": "intersect", "field": "ids"},
        output={"merged": StructuredOutput},
        output_schema=Ids,
    )
    audit = node.agent(
        "audit",
        harness="codex",
        prompt="audit",
        inputs={"checked": merge.merged},
        output_schema=Ids,
    )
    report = node.command(
        "report",
        op="project",
        inputs={"audit": audit.summary},
        spec={"ids": "audit.ids"},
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
