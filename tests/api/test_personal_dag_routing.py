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
    version = await scenario.deploy(body)

    linked = await scenario.run_version(version, {}, single)
    linked_states = scenario.states
    reviewed = await scenario.run_version(version, {}, many)
    review_states = scenario.states
    await scenario.run_version(version, {}, {**single, "link": {}}, fails=True)

    assert linked == single["link"]
    assert linked_states["review"] == "skipped"
    assert reviewed == many["review"]
    assert review_states["link"] == "skipped"
    assert scenario.states["link"] == "failed"
    assert scenario.states["audit"] == "upstream_failed"
