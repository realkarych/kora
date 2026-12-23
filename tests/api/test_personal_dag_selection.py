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
        harness="codex",
        prompt="old",
        inputs={"ddl": select("$params", "schema.old")},
        output_schema=Note,
    )
    new = node.agent(
        "new",
        harness="codex",
        prompt="new",
        inputs={"ddl": select("$params", "schema.new")},
        output_schema=Note,
    )
    previous = node.transform(
        "previous",
        op="project",
        inputs={"value": old.summary},
        spec={"text": "value.text"},
        output_schema=Note,
    )
    current = node.transform(
        "current",
        op="project",
        inputs={"value": new.summary},
        spec={"text": "value.text"},
        output_schema=Note,
    )
    delta = node.agent(
        "delta",
        harness="codex",
        prompt="delta",
        inputs={"before": previous.output, "after": current.output},
        output_schema=Change,
        output={"summary": StructuredOutput},
    )
    compat = node.agent(
        "compat",
        harness="codex",
        prompt="compat",
        inputs={
            "column": select(delta.summary, "field"),
            "type": select(current.output, "text"),
        },
        output_schema=Note,
    )
    migration = node.agent(
        "migration",
        harness="codex",
        prompt="migration",
        inputs={"change": delta.summary, "risk": compat.summary},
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
