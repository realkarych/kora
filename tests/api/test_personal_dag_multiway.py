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
        harness="codex",
        prompt="search",
        inputs={"query": "$params"},
        output_schema=Ids,
    )
    zero = node.transform(
        "zero",
        op="project",
        inputs={"result": search.summary},
        spec={"text": {"literal": "zero"}},
        output_schema=Note,
    )
    one = node.transform(
        "one",
        op="project",
        inputs={"result": search.summary},
        spec={"text": {"literal": "one"}},
        output_schema=Note,
    )
    many = node.transform(
        "many",
        op="project",
        inputs={"result": search.summary},
        spec={"text": {"literal": "many"}},
        output_schema=Note,
    )
    """
    nested = """
    branch(
        "empty",
        inputs={"ids": select(search.summary, "ids")},
        when="size(inputs.ids) == 0",
        then=zero,
        otherwise=nonempty,
    )
    nonempty = branch(
        "nonempty",
        inputs={"match": search.summary},
        when="size(inputs.match.ids) == 1",
        then=one,
        otherwise=many,
    )
    """
    cases = """
    branch(
        "route",
        inputs={"result": search.summary},
        cases=[
            ("size(inputs.result.ids) == 0", [zero]),
            ("size(inputs.result.ids) <= 1", (one,)),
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
