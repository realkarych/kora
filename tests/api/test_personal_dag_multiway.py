import pytest

from tests.api.personal_dag_support import (
    Scenario,
    api_capture,
    preparer,
    scenario,
    storage_dir,
)

__all__ = ["api_capture", "preparer", "scenario", "storage_dir"]


@pytest.mark.asyncio
async def test_g38_nested_and_ordered_multiway(scenario: Scenario) -> None:
    nodes = """
    search = node.agent(
        "search",
        harness=Harness.CODEX,
        prompt="search",
        inputs=[Input("query", PARAMS)],
        output_schema=Ids,
    )
    zero = node.transform(
        "zero",
        inputs=[Input("result", search.summary)],
        op=Project([Constant("text", "zero")]),
        output_schema=Note,
    )
    one = node.transform(
        "one",
        inputs=[Input("result", search.summary)],
        op=Project([Constant("text", "one")]),
        output_schema=Note,
    )
    many = node.transform(
        "many",
        inputs=[Input("result", search.summary)],
        op=Project([Constant("text", "many")]),
        output_schema=Note,
    )
    """
    nested = """
    nonempty = branch(
        "nonempty",
        inputs=[Input("match", search.summary)],
        when="size(inputs.match.ids) == 1",
        then=one,
        otherwise=many,
    )
    branch(
        "empty",
        inputs=[Input("ids", select(search.summary, "ids"))],
        when="size(inputs.ids) == 0",
        then=zero,
        otherwise=nonempty,
    )
    """
    cases = """
    branch(
        "route",
        inputs=[Input("result", search.summary)],
        cases=[
            Case(when="size(inputs.result.ids) == 0", then=[zero]),
            Case(when="size(inputs.result.ids) <= 1", then=(one,)),
        ],
        default=many,
    )
    """

    for routing, ids, expected in (
        (nested, [], "zero"),
        (nested, ["A"], "one"),
        (nested, ["A", "B"], "many"),
        (cases, [], "zero"),
        (cases, ["A", "B"], "many"),
    ):
        result = await scenario.execute(
            nodes + routing, {}, {"search": {"ids": [*ids]}}
        )

        assert result == {"text": expected}
        assert {
            key
            for key in ("zero", "one", "many")
            if scenario.states[key] == "succeeded"
        } == {expected}
        if routing == nested:
            assert scenario.states["nonempty"] == (
                "skipped" if not ids else "succeeded"
            )
