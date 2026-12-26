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
        inputs=[Input("data", PARAMS)],
        op=Project([Copy("ids", "data.ids")]),
        output_schema=Ids,
    )
    c = node.agent(
        "c",
        harness=Harness.CODEX,
        prompt="c",
        inputs=[Input("batch", split.output)],
        output_schema=Ids,
    )
    b = node.agent(
        "b",
        harness=Harness.CODEX,
        prompt="b",
        inputs=[Input("batch", split.output)],
        output_schema=Ids,
    )
    a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="a",
        inputs=[Input("batch", split.output)],
        output_schema=Ids,
    )
    merge = node.transform(
        "merge",
        inputs=[
            Input("expected", select(split.output, "ids")),
            Input("first", select(a.summary, "ids")),
            Input("second", select(b.summary, "ids")),
            Input("third", select(c.summary, "ids")),
        ],
        op=Merge(mode=MergeMode.UNION, coverage="expected", field="ids"),
        output_schema=Ids,
    )
    publish = node.transform(
        "publish",
        inputs=[Input("batch", merge.output)],
        op=Project([Copy("ids", "batch.ids")]),
        output_schema=Ids,
    )
    review = node.transform(
        "review",
        inputs=[Input("batch", merge.output)],
        op=Project([Constant("text", "review")]),
        output_schema=Note,
    )
    branch(
        "route",
        inputs=[Input("batch", merge.output), Input("original", split.output)],
        when="size(inputs.batch.ids) == size(inputs.original.ids)",
        then=publish,
        otherwise=review,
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
