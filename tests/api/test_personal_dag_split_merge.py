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
    version = await scenario.deploy(body)

    result = await scenario.run_version(version, params, answers)
    states = scenario.states
    await scenario.run_version(
        version, params, {**answers, "b": {"ids": ["A"]}}, fails=True
    )
    duplicate = scenario.states
    await scenario.run_version(
        version, params, {**answers, "b": {"ids": []}}, fails=True
    )

    assert result == params
    assert states["review"] == "skipped"
    for failed in (duplicate, scenario.states):
        assert failed["merge"] == "failed"
        assert failed["publish"] == failed["review"] == "upstream_failed"
