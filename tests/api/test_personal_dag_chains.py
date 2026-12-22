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
async def test_g36_chain_binds_every_revision(scenario: Scenario) -> None:
    body = """
    facts = node.agent(
        "facts",
        harness="codex",
        prompt="facts",
        inputs={"notes": "$params"},
        output_schema=Note,
    )
    draft = node.agent(
        "draft",
        harness="codex",
        prompt="draft",
        inputs={"notes": "$params", "facts": facts.summary},
        output_schema=Note,
    )
    review = node.agent(
        "review",
        harness="codex",
        prompt="review",
        inputs={"notes": "$params", "draft": draft.summary},
        output_schema=Note,
    )
    revision = node.agent(
        "revision",
        harness="codex",
        prompt="revision",
        inputs={"notes": "$params", "review": review.summary},
        output_schema=Note,
    )
    verify = node.agent(
        "verify",
        harness="codex",
        prompt="verify",
        inputs={"notes": "$params", "revision": revision.summary},
        output_schema=Note,
    )
    """
    facts: JsonObject = {"text": "CSV for 7 days"}
    answers: dict[str, JsonObject] = {
        "facts": facts,
        "draft": {"text": "CSV and ZIP for 7 days"},
        "review": {"text": "ZIP unsupported"},
        "revision": facts,
        "verify": facts,
    }

    result = await scenario.execute(body, facts, answers)
    versions = (
        await scenario.client.list_run_artifacts("default", scenario.run_id)
    ).response.items
    summaries = {
        item.node_path: item.id for item in versions if item.output_name == "summary"
    }
    lineage = {
        name: (
            await scenario.client.get_artifact_lineage(
                "default", summaries[name], direction="upstream"
            )
        ).response.items
        for name in tuple(answers)[1:]
    }

    assert result == facts
    assert len(versions) == 10
    previous = None
    for name in answers:
        assert scenario.prompts[name]["notes"] == facts
        if previous:
            assert scenario.prompts[name][previous] == answers[previous]
            edges = lineage[name]
            assert [
                (edge.input_name, edge.consumed_artifact_version_id) for edge in edges
            ] == [(previous, summaries[previous])]
        previous = name


@pytest.mark.asyncio
async def test_feedback_report_can_feed_a_typed_transform(scenario: Scenario) -> None:
    body = """
    left = node.agent(
        "left", harness="codex", prompt="left", inputs={"issue":"$params"},
        output_schema=Ids,
    )
    right = node.agent(
        "right", harness="codex", prompt="right", inputs={"issue":"$params"},
        output_schema=Ids,
    )
    compare = node.command(
        "compare", cmd=["python","-m","kora.standalone.feedback_report"],
        inputs={"data":"$params","left":left.summary,"right":right.summary},
        output={"report": StructuredOutput}, output_file="report.json",
    )
    result = node.transform(
        "result", op="project", inputs={"c":compare.report},
        spec={"ids":"c.both"}, output_schema=Ids,
    )
    """
    params: JsonObject = {"items": [{"id": "B"}, {"id": "A"}], "request": "find"}
    matches: JsonObject = {"ids": ["A", "B"]}

    output = await scenario.execute(body, params, {"left": matches, "right": matches})

    assert output == {"ids": ["B", "A"]}


@pytest.mark.asyncio
async def test_feedback_accepts_a_chain_with_a_terminal_report(
    scenario: Scenario,
) -> None:
    body = """
    first = node.agent(
        "first", harness="codex", prompt="first",
        inputs={"query":"$params"}, output_schema=Ids,
    )
    check = node.agent(
        "check", harness="codex", prompt="check",
        inputs={"draft":first.summary}, output_schema=Ids,
    )
    link = node.command(
        "link", cmd=["python","-m","kora.standalone.feedback_report"],
        inputs={"data":"$params","matches":check.summary},
        output={"report": StructuredOutput}, output_file="report.json",
    )
    """
    params: JsonObject = {"items": [{"id": "B"}, {"id": "A"}], "request": "find"}
    matches: JsonObject = {"ids": ["A"]}

    result = await scenario.execute(body, params, {"first": matches, "check": matches})

    assert result == {"selected": ["A"]}
    assert scenario.prompts["check"] == {"draft": matches}
