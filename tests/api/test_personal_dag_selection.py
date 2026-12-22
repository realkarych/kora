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


@pytest.mark.asyncio
async def test_g43_static_split_and_exactly_once_merge(scenario: Scenario) -> None:
    body = """
    split = node.transform(
        "split",
        op="project",
        inputs={"data": "$params"},
        spec={"ids": "data.ids"},
        output_schema=Ids,
    )
    c = node.agent(
        "c",
        harness="codex",
        prompt="c",
        inputs={"batch": split.output},
        output_schema=Ids,
    )
    b = node.agent(
        "b",
        harness="codex",
        prompt="b",
        inputs={"batch": split.output},
        output_schema=Ids,
    )
    a = node.agent(
        "a",
        harness="codex",
        prompt="a",
        inputs={"batch": split.output},
        output_schema=Ids,
    )
    merge = node.transform(
        "merge",
        op="merge",
        inputs={
            "expected": select(split.output, "ids"),
            "first": select(a.summary, "ids"),
            "second": select(b.summary, "ids"),
            "third": select(c.summary, "ids"),
        },
        spec={"mode": "union", "coverage": "expected", "field": "ids"},
        output_schema=Ids,
    )
    branch(
        "route",
        inputs={"batch": merge.output, "original": split.output},
        when="size(inputs.batch.ids) == size(inputs.original.ids)",
        then=publish,
        otherwise=review,
    )
    publish = node.transform(
        "publish",
        op="project",
        inputs={"batch": merge.output},
        spec={"ids": "batch.ids"},
        output_schema=Ids,
    )
    review = node.transform(
        "review",
        op="project",
        inputs={"batch": merge.output},
        spec={"text": {"literal": "review"}},
        output_schema=Note,
    )
    """
    params: JsonObject = {"ids": ["A", "B", "C"]}
    answers: dict[str, JsonObject] = {
        "a": {"ids": ["A"]},
        "b": {"ids": ["B"]},
        "c": {"ids": ["C"]},
    }

    result = await scenario.execute(body, params, answers)
    states = scenario.states
    await scenario.execute(body, params, {**answers, "b": {"ids": ["A"]}}, fails=True)
    duplicate = scenario.states
    await scenario.execute(body, params, {**answers, "b": {"ids": []}}, fails=True)

    assert result == params
    assert states["review"] == "skipped"
    for failed in (duplicate, scenario.states):
        assert failed["merge"] == "failed"
        assert failed["publish"] == failed["review"] == "upstream_failed"
