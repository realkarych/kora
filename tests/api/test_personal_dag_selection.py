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
async def test_g41_mixed_projection_to_migration(scenario: Scenario) -> None:
    body = """
    old = node.agent(
        "old",
        harness=Harness.CODEX,
        prompt="old",
        inputs=[Input("ddl", select(PARAMS, "schema.old"))],
        output_schema=Note,
    )
    new = node.agent(
        "new",
        harness=Harness.CODEX,
        prompt="new",
        inputs=[Input("ddl", select(PARAMS, "schema.new"))],
        output_schema=Note,
    )
    previous = node.transform(
        "previous",
        inputs=[Input("value", old.summary)],
        op=Project([Copy("text", "value.text")]),
        output_schema=Note,
    )
    current = node.transform(
        "current",
        inputs=[Input("value", new.summary)],
        op=Project([Copy("text", "value.text")]),
        output_schema=Note,
    )
    delta = node.agent(
        "delta",
        harness=Harness.CODEX,
        prompt="delta",
        inputs=[Input("before", previous.output), Input("after", current.output)],
        output_schema=Change,
        outputs=[StructuredOutput("summary")],
    )
    compat = node.agent(
        "compat",
        harness=Harness.CODEX,
        prompt="compat",
        inputs=[
            Input("column", select(delta.summary, "field")),
            Input("type", select(current.output, "text")),
        ],
        output_schema=Note,
    )
    migration = node.agent(
        "migration",
        harness=Harness.CODEX,
        prompt="migration",
        inputs=[Input("change", delta.summary), Input("risk", compat.summary)],
        output_schema=Note,
    )
    """
    params: JsonObject = {"schema": {"old": "total INT", "new": "total TEXT"}}
    answers: dict[str, JsonObject] = {
        "old": {"text": "INT"},
        "new": {"text": "TEXT"},
        "delta": {"field": "total"},
        "compat": {"text": "breaking"},
        "migration": {"text": "cast total to TEXT"},
    }

    result = await scenario.execute(body, params, answers)

    assert scenario.prompts["old"] == {"ddl": "total INT"}
    assert scenario.prompts["delta"] == {
        "before": answers["old"],
        "after": answers["new"],
    }
    assert scenario.prompts["compat"] == {"column": "total", "type": "TEXT"}
    assert scenario.prompts["migration"] == {
        "change": answers["delta"],
        "risk": answers["compat"],
    }
    assert result == answers["migration"]
