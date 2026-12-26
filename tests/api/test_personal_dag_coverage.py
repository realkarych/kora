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
async def test_g42_language_checks_coverage_and_customer_totals(
    scenario: Scenario,
) -> None:
    body = """
    en = node.agent(
        "en",
        harness=Harness.CODEX,
        prompt="en",
        inputs=[Input("messages", PARAMS)],
        output_schema=Batch,
    )
    es = node.agent(
        "es",
        harness=Harness.CODEX,
        prompt="es",
        inputs=[Input("messages", PARAMS)],
        output_schema=Batch,
    )
    ru = node.agent(
        "ru",
        harness=Harness.CODEX,
        prompt="ru",
        inputs=[Input("messages", PARAMS)],
        output_schema=Batch,
    )
    english = node.agent(
        "english",
        harness=Harness.CODEX,
        prompt="english",
        inputs=[Input("draft", en.summary)],
        output_schema=Batch,
    )
    spanish = node.agent(
        "spanish",
        harness=Harness.CODEX,
        prompt="spanish",
        inputs=[Input("draft", es.summary)],
        output_schema=Batch,
    )
    russian = node.agent(
        "russian",
        harness=Harness.CODEX,
        prompt="russian",
        inputs=[Input("draft", ru.summary)],
        output_schema=Batch,
    )
    combine = node.transform(
        "combine",
        inputs=[
            Input("reference", select(PARAMS, "messages")),
            Input("en", select(english.summary, "items")),
            Input("es", select(spanish.summary, "items")),
            Input("ru", select(russian.summary, "items")),
        ],
        op=Merge(
            mode=MergeMode.CONCAT,
            coverage="reference",
            group_count="language",
            distinct_count="customer_id",
        ),
        output_schema=Schema(type=JsonType.OBJECT),
    )
    totals = node.transform(
        "totals",
        inputs=[Input("result", combine.output)],
        op=Project([
            Copy("customers", "result.distinct_count"),
            Copy("counts", "result.group_count"),
            Copy("messages", "result.items"),
        ]),
        output_schema=Schema(type=JsonType.OBJECT),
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
