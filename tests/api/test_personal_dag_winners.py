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
async def test_g44_winner_and_tie_use_declared_candidate_order(
    scenario: Scenario,
) -> None:
    body = """
    sample = node.agent(
        "sample",
        harness="codex",
        prompt="sample",
        inputs={"question": "$params"},
        output_schema=Note,
    )
    a = node.agent(
        "a",
        harness="codex",
        prompt="a",
        inputs={"task": sample.summary},
        output_schema=Note,
    )
    b = node.agent(
        "b",
        harness="codex",
        prompt="b",
        inputs={"task": sample.summary},
        output_schema=Note,
    )
    assess_b = node.agent(
        "assess_b",
        harness="codex",
        prompt="assess_b",
        inputs={"task": sample.summary, "answer": b.summary},
        output_schema=Score,
    )
    assess_a = node.agent(
        "assess_a",
        harness="codex",
        prompt="assess_a",
        inputs={"task": sample.summary, "answer": a.summary},
        output_schema=Score,
    )
    best = node.transform(
        "best",
        op="compare",
        inputs={"fast": assess_a.summary, "exact": assess_b.summary},
        spec={"mode": "winner"},
        output_schema=Winner,
    )
    branch(
        "route",
        inputs={"choice": best.output},
        when="inputs.choice.winner == 'fast'",
        then=why_a,
        otherwise=why_b,
    )
    why_a = node.agent(
        "why_a",
        harness="codex",
        prompt="why_a",
        inputs={"selection": best.output, "answer": a.summary},
        output_schema=Note,
    )
    why_b = node.agent(
        "why_b",
        harness="codex",
        prompt="why_b",
        inputs={"selection": best.output, "answer": b.summary},
        output_schema=Note,
    )
    """
    answers: dict[str, JsonObject] = {
        "sample": {"text": "2 + 2"},
        "a": {"text": "3"},
        "b": {"text": "4"},
        "assess_a": {"score": 0},
        "assess_b": {"score": 1},
        "why_b": {"text": "exact is correct"},
    }
    tie: dict[str, JsonObject] = {
        **answers,
        "a": {"text": "4"},
        "assess_a": {"score": 1},
        "why_a": {"text": "fast ties"},
    }
    version = await scenario.deploy(body)

    exact = await scenario.run_version(version, {}, answers)
    prompts = dict(scenario.prompts)
    fast = await scenario.run_version(version, {}, tie)

    assert exact == answers["why_b"]
    assert prompts["assess_b"] == {"task": answers["sample"], "answer": answers["b"]}
    assert "why_a" not in prompts
    assert prompts["why_b"]["selection"] == {"winner": "exact", "score": 1}
    assert fast == tie["why_a"]
    assert scenario.prompts["why_a"]["selection"] == {"winner": "fast", "score": 1}
    assert "why_b" not in scenario.prompts
