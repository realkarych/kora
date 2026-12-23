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
async def test_g37_comparison_routes_and_attributes_conflicts(
    scenario: Scenario,
) -> None:
    body = """
    lexical = node.agent(
        "lexical",
        harness="codex",
        prompt="lexical",
        inputs={"issue": "$params"},
        output_schema=Ids,
    )
    semantic = node.agent(
        "semantic",
        harness="codex",
        prompt="semantic",
        inputs={"issue": "$params"},
        output_schema=Ids,
    )
    delta = node.transform(
        "delta",
        op="compare",
        inputs={
            "left": select(lexical.summary, "ids"),
            "right": select(semantic.summary, "ids"),
        },
        spec={"mode": "sets"},
        output={"comparison": StructuredOutput},
        output_schema=Comparison,
    )
    branch(
        "route",
        inputs={"delta": delta.comparison},
        when="size(inputs.delta.conflicts) == 0",
        then=recommend,
        otherwise=review,
    )
    recommend = node.transform(
        "recommend",
        op="project",
        inputs={"c": delta.comparison},
        spec={"ids": "c.both"},
        output_schema=Ids,
    )
    review = node.transform(
        "review",
        op="project",
        inputs={"c": delta.comparison},
        spec={"both": "c.both", "conflicts": "c.conflicts"},
        output_schema={"type": "object"},
    )
    """
    params: JsonObject = {"issue": "checkout/E17"}
    mixed: dict[str, JsonObject] = {
        "lexical": {"ids": ["B", "A"]},
        "semantic": {"ids": ["C", "B"]},
    }
    clean: JsonObject = {"ids": ["B"]}

    result = await scenario.execute(body, params, mixed)
    conflict_states = scenario.states
    reordered = await scenario.execute(
        body, params, {"lexical": {"ids": ["A", "B"]}, "semantic": {"ids": ["B", "C"]}}
    )
    recommendation = await scenario.execute(
        body, params, {"lexical": clean, "semantic": clean}
    )

    assert (
        result
        == reordered
        == {
            "both": ["B"],
            "conflicts": [
                {"id": "A", "source": "left"},
                {"id": "C", "source": "right"},
            ],
        }
    )
    assert conflict_states["recommend"] == "skipped"
    assert recommendation == clean
    assert scenario.states["review"] == "skipped"
