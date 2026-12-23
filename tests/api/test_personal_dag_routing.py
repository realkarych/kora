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
async def test_g35_audit_only_the_active_branch(scenario: Scenario) -> None:
    body = """
    search = node.agent(
        "search",
        harness="codex",
        prompt="search",
        inputs={"data": "$params"},
        output_schema=Ids,
    )
    link = node.agent(
        "link",
        harness="codex",
        prompt="link",
        inputs={"match": search.summary},
        output_schema=Note,
    )
    review = node.agent(
        "review",
        harness="codex",
        prompt="review",
        inputs={"match": search.summary},
        output_schema=Note,
    )
    branch(
        "route",
        inputs={"choice": search.summary},
        when="size(inputs.choice.ids) == 1",
        then=link,
        otherwise=review,
    )
    audit = node.transform(
        "audit",
        op="project",
        inputs={"a": optional(link.summary), "b": optional(review.summary)},
        spec={"text": {"coalesce": ["a.text", "b.text"]}},
        trigger_rule="none_failed_min_one_success",
        output_schema=Note,
    )
    """
    single: dict[str, JsonObject] = {
        "search": {"ids": ["A"]},
        "link": {"text": "linked"},
    }
    many: dict[str, JsonObject] = {
        "search": {"ids": ["A", "B"]},
        "review": {"text": "review"},
    }

    linked = await scenario.execute(body, {}, single)
    linked_states = scenario.states
    reviewed = await scenario.execute(body, {}, many)
    review_states = scenario.states
    await scenario.execute(body, {}, {**single, "link": {}}, fails=True)

    assert linked == single["link"]
    assert linked_states["review"] == "skipped"
    assert reviewed == many["review"]
    assert review_states["link"] == "skipped"
    assert scenario.states["link"] == "failed"
    assert scenario.states["audit"] == "upstream_failed"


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
