from pathlib import Path

import pytest
from pydantic import MISSING, ValidationError

from kora.graph import CompiledGraph, CompileFindings, compile_graph
from kora.ir import GraphDocument, export_ir
from kora.ir.review import ReviewRule

RETURNS = '''from typing import Literal
from pydantic import BaseModel, Field
from kora.graph import PARAMS, Harness, Input, Review, Runtime, graph, node

class Params(BaseModel):
    message: str = Field(min_length=1)

class Decision(BaseModel):
    topic: Literal["accept", "deny", "escalate"]

@graph(namespace="default", runtime=Runtime.LOCAL, params=Params,
    review=Review(task="returns", step="classify", field="topic",
        outcomes=["accept", "deny", "escalate"], refusals=["escalate"],
        baseline="escalate", critical=[{"expected":"deny","observed":"accept"}]))
def returns():
    _classify = node.agent(
        "classify", harness=Harness.CODEX, inputs=[Input("data", PARAMS)],
        prompt="""Decide whether to accept or deny a return. Escalate if unsure.""",
        output_schema=Decision,
    )
'''
QUESTION = "Does the request meet the return policy?"
LEGACY = RETURNS.replace(', critical=[{"expected":"deny","observed":"accept"}]', "")


def test_review_fields_round_trip_independently_and_preserve_legacy_digest(
    tmp_path: Path,
) -> None:
    path = tmp_path / "graph.py"
    rules: list[ReviewRule] = []

    for source in (LEGACY, RETURNS):
        for extra in ("", f', criterion="{QUESTION}"'):
            path.write_text(source.replace("))\ndef", extra + "))\ndef"))
            compiled = compile_graph(path)
            assert isinstance(compiled, CompiledGraph), compiled
            document = GraphDocument.model_validate(compiled.document)
            assert export_ir(document) == compiled.document
            rule = document.graph.review
            assert rule is not MISSING
            rules.append(rule)

    legacy, criterion, critical, both = rules
    assert legacy.digest == (
        "54e17096f11ac10f0745a4eca793201761b79b87a99e220d303cff810b7dc608"
    )
    assert len({rule.digest for rule in rules}) == 4
    assert legacy.critical is criterion.critical is MISSING
    assert legacy.criterion is critical.criterion is MISSING
    assert both.criterion == criterion.criterion == QUESTION
    assert QUESTION not in repr(both)
    assert both.critical == critical.critical
    assert export_ir(both)["critical"] == [{"expected": "deny", "observed": "accept"}]


@pytest.mark.parametrize(
    "invalid",
    [
        {"criterion": None},
        {"criterion": ""},
        {"criterion": "   "},
        {"criterion": "a\nb"},
        {"criterion": "a" * 513},
        {"critical": []},
        {"critical": [{"expected": "deny", "observed": "deny"}]},
        {"critical": [{"expected": "deny", "observed": "other"}]},
        {"critical": [{"expected": "other", "observed": "deny"}]},
        {"critical": [{"expected": "deny", "observed": "accept"}] * 2},
        {"critical": [{"expected": "deny", "observed": "accept", "x-extra": 1}]},
        {
            "outcomes": ["billing", "other", "escalate"],
            "critical": [{"expected": "other", "observed": "billing"}],
        },
    ],
)
def test_invalid_review_fields_are_rejected_in_ir(invalid: dict[str, object]) -> None:
    fields = {
        "kind": "field_equals.v1",
        "task": "returns",
        "step": "classify",
        "field": "topic",
        "outcomes": ["accept", "deny", "escalate"],
        "refusals": ["escalate"],
        "baseline": "escalate",
        **invalid,
    }

    with pytest.raises(ValidationError):
        ReviewRule.model_validate(fields)


@pytest.mark.parametrize("option", ['criterion=" "', "critical=[]"])
def test_invalid_review_fields_are_rejected_in_source(
    tmp_path: Path, option: str
) -> None:
    path = tmp_path / "graph.py"
    path.write_text(LEGACY.replace("))\ndef", f", {option}))\ndef"))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert result.diagnostics.errors[0].code == "DSL003"
