import pytest

from kora.ir.json import JsonObject, JsonValue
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

    result = await scenario.execute(body, {}, answers)
    checked = scenario.prompts["audit"]
    empty = await scenario.execute(
        body, {}, {**answers, "card": {"ids": []}, "audit": {"ids": []}}
    )
    empty_checked = scenario.prompts["audit"]
    await scenario.execute(body, {}, {**answers, "card": {}}, fails=True)

    assert result == {"ids": ["B"]}
    assert checked == {"checked": result}
    assert empty == {"ids": []}
    assert empty_checked == {"checked": empty}
    assert scenario.states["merge"] == scenario.states["report"] == "upstream_failed"


@pytest.mark.asyncio
async def test_g42_language_checks_coverage_and_customer_totals(
    scenario: Scenario,
) -> None:
    body = """
    en = node.agent(
        "en",
        harness="codex",
        prompt="en",
        inputs={"messages": "$params"},
        output_schema=Batch,
    )
    es = node.agent(
        "es",
        harness="codex",
        prompt="es",
        inputs={"messages": "$params"},
        output_schema=Batch,
    )
    ru = node.agent(
        "ru",
        harness="codex",
        prompt="ru",
        inputs={"messages": "$params"},
        output_schema=Batch,
    )
    english = node.agent(
        "english",
        harness="codex",
        prompt="english",
        inputs={"draft": en.summary},
        output_schema=Batch,
    )
    spanish = node.agent(
        "spanish",
        harness="codex",
        prompt="spanish",
        inputs={"draft": es.summary},
        output_schema=Batch,
    )
    russian = node.agent(
        "russian",
        harness="codex",
        prompt="russian",
        inputs={"draft": ru.summary},
        output_schema=Batch,
    )
    combine = node.transform(
        "combine",
        op="merge",
        inputs={
            "reference": select("$params", "messages"),
            "en": select(english.summary, "items"),
            "es": select(spanish.summary, "items"),
            "ru": select(russian.summary, "items"),
        },
        spec={
            "mode": "concat",
            "coverage": "reference",
            "group_count": "language",
            "distinct_count": "customer_id",
        },
        output_schema={"type": "object"},
    )
    totals = node.transform(
        "totals",
        op="project",
        inputs={"result": combine.output},
        spec={
            "customers": "result.distinct_count",
            "counts": "result.group_count",
            "messages": "result.items",
        },
        output_schema={"type": "object"},
    )
    """
    rows: list[JsonValue] = [
        {"id": "M1", "customer_id": "C1", "language": "en"},
        {"id": "M2", "customer_id": "C2", "language": "es"},
        {"id": "M3", "customer_id": "C3", "language": "ru"},
        {"id": "M4", "customer_id": "C1", "language": "en"},
    ]
    en: JsonObject = {"items": [rows[0], rows[3]]}
    es: JsonObject = {"items": [rows[1]]}
    ru: JsonObject = {"items": [rows[2]]}
    answers = {
        "en": en,
        "english": en,
        "es": es,
        "spanish": es,
        "ru": ru,
        "russian": ru,
    }

    result = await scenario.execute(body, {"messages": rows}, answers)

    assert result == {
        "customers": 3,
        "counts": {"en": 2, "es": 1, "ru": 1},
        "messages": [rows[0], rows[3], rows[1], rows[2]],
    }
    assert scenario.prompts["russian"] == {"draft": ru}
