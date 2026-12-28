from pathlib import Path

import pytest

from kora.graph import CompileFindings, compile_graph
from kora.ir.json import JsonObject
from tests.api.personal_dag_support import (
    HEADER,
    Scenario,
    api_capture,
    preparer,
    scenario,
    storage_dir,
)

__all__ = ["api_capture", "preparer", "scenario", "storage_dir"]


@pytest.mark.parametrize(
    ("operation", "count", "message"),
    [
        ("CompareSets", 1, "CompareSets requires exactly two input ports."),
        ("CompareSets", 3, "CompareSets requires exactly two input ports."),
        ("PickWinner", 1, "PickWinner requires at least two input ports."),
    ],
)
def test_comparison_rejects_wrong_input_count(
    tmp_path: Path, operation: str, count: int, message: str
) -> None:
    path = tmp_path / "graph.py"
    inputs = ", ".join(
        f'Input("item{i}", select(PARAMS, "item{i}"))' for i in range(count)
    )
    source = f"""{HEADER}
    comparison = node.transform(
        "comparison",
        inputs=[{inputs}],
        op={operation}(),
        output_schema=Schema(type=JsonType.OBJECT),
    )
"""
    path.write_text(source)

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    (finding,) = result.diagnostics.errors
    assert finding.code == "DSL003"
    assert finding.node == "comparison"
    assert finding.message == message
    assert finding.location is not None
    assert finding.location.line == source.split("op=")[0].count("\n") + 1


@pytest.mark.asyncio
async def test_g37_comparison_routes_and_attributes_conflicts(
    scenario: Scenario,
) -> None:
    body = """
    lexical = node.agent(
        "lexical",
        harness=Harness.CODEX,
        prompt="lexical",
        inputs=[Input("issue", PARAMS)],
        output_schema=Ids,
    )
    semantic = node.agent(
        "semantic",
        harness=Harness.CODEX,
        prompt="semantic",
        inputs=[Input("issue", PARAMS)],
        output_schema=Ids,
    )
    delta = node.transform(
        "delta",
        inputs=[
            Input("left", select(lexical.summary, "ids")),
            Input("right", select(semantic.summary, "ids")),
        ],
        op=CompareSets(),
        outputs=[StructuredOutput("comparison")],
        output_schema=Comparison,
    )
    recommend = node.transform(
        "recommend",
        inputs=[Input("c", delta.port)],
        op=Project([Copy("ids", "c.both")]),
        output_schema=Ids,
    )
    review = node.transform(
        "review",
        inputs=[Input("c", delta.port)],
        op=Project([Copy("both", "c.both"), Copy("conflicts", "c.conflicts")]),
        output_schema=Schema(type=JsonType.OBJECT),
    )
    branch(
        "route",
        inputs=[Input("delta", delta.port)],
        when="size(inputs.delta.conflicts) == 0",
        then=recommend,
        otherwise=review,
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
