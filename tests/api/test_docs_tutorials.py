import json
import shlex
from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.models.run_events import RunEventPage
from kora.models.run_result import RunResult
from kora.models.run_review import ReviewReceipt, RunReview
from scripts.ci.check_docs import FENCE, check_examples
from tests.api.deployment_cases import preparer
from tests.api.personal_mcp import running_worker
from tests.api.support import api_capture, storage_dir
from tests.api.test_readme_examples import personal
from tests.cli.process import kora

__all__ = ["api_capture", "preparer", "storage_dir"]

ROOT = Path(__file__).resolve().parents[2]
GUIDES = ROOT / "docs/src/content/docs"
CI_DECISION = ROOT / "examples/ci-decision/graph.py"


def test_readme_shows_the_ci_decision_graph() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    canonical = CI_DECISION.read_text(encoding="utf-8")

    blocks = FENCE.findall(readme)
    (example,) = [code for kind, code in blocks if kind == "python"]
    (compile_command,) = [
        code
        for kind, code in blocks
        if kind == "sh" and code.startswith("kora compile ")
    ]

    assert example == canonical
    assert 'href="https://realkarych.github.io/kora/">Documentation</a>' in readme
    assert (
        "[Start the CI tutorial](https://realkarych.github.io/kora/ci-tutorial/)"
        in readme
    )
    assert shlex.split(compile_command) == [
        "kora",
        "compile",
        "graph.py",
        "--format",
        "json",
    ]


@pytest.mark.parametrize(
    ("directory", "title", "fragment"),
    [
        (GUIDES, "Kora overview", "check-the-result"),
        (GUIDES / "ru", "Обзор Kora", "как-понять-что-всё-получилось"),
    ],
)
def test_overview_preserves_tutorial_bookmarks_and_return_path(
    directory: Path, title: str, fragment: str
) -> None:
    lessons = ("ci-tutorial", "ci-run", "ci-check", "ci-improve")

    overview = (directory / "index.md").read_text(encoding="utf-8")
    pages = [(directory / f"{name}.md").read_text(encoding="utf-8") for name in lessons]

    assert f'title: "{title}"' in overview
    assert "data-lesson" not in overview
    assert f'id="{fragment}"' in overview
    assert f"](./ci-tutorial.md#{fragment})" in overview
    for target in ("ci-tutorial", "install", "coding", "team", "improve"):
        assert f"](./{target}.md" in overview
    assert "](./index.md)" in pages[0]
    for number, page in enumerate(pages, start=1):
        assert f'data-lesson: "{number}"' in page
    for page, successor in zip(pages[:-1], lessons[1:], strict=True):
        assert f"](./{successor}.md)" in page
    assert "](./examples.md#" in pages[-1]


@pytest.mark.asyncio
async def test_ci_tutorial_compiles_one_file_offline(tmp_path: Path) -> None:
    command, sample = check_examples(
        GUIDES / "ci-tutorial.md", GUIDES / "ru/ci-tutorial.md"
    )
    graph = tmp_path / "graph.py"
    graph.write_bytes(CI_DECISION.read_bytes())
    args = shlex.split(command)

    result = await kora(["compile", str(graph), *args[3:]], {"HOME": str(tmp_path)})
    document = json.loads(result.stdout)["graph"]

    assert args == ["kora", "compile", "graph.py", "--format", "json"]
    assert result.code == 0
    assert json.loads(sample) == {
        "graph": {
            "id": document["id"],
            "nodes": {
                name: {"kind": node["kind"]} for name, node in document["nodes"].items()
            },
        }
    }


@pytest.mark.asyncio
async def test_team_comparison_compiles_the_documented_rule(tmp_path: Path) -> None:
    blocks = check_examples(GUIDES / "compare.md", GUIDES / "ru/compare.md")
    source, command = blocks[-2:]
    graph = tmp_path / "graph.py"
    graph.write_text(source, encoding="utf-8")
    args = shlex.split(command)

    result = await kora(["compile", str(graph), *args[3:]], {"HOME": str(tmp_path)})

    assert result.code == 0
    assert args[:3] == ["kora", "compile", "graph.py"]
    rule = json.loads(result.stdout)["graph"]["review"]
    assert rule["outcomes"] == ["accept", "deny", "escalate"]
    assert rule["critical"] == [{"expected": "deny", "observed": "accept"}]


def test_first_tutorial_examples_match_across_languages() -> None:
    english = (GUIDES / "first-graph.md").read_text(encoding="utf-8")
    russian = (GUIDES / "ru/first-graph.md").read_text(encoding="utf-8")
    reference = (GUIDES / "dsl.md").read_text(encoding="utf-8")

    english_blocks = FENCE.findall(english)
    russian_blocks = FENCE.findall(russian)
    (imports,) = [code for kind, code in FENCE.findall(reference) if kind == "python"]
    (source,) = [code for kind, code in english_blocks if kind == "python"]

    assert english_blocks == russian_blocks
    assert imports in source


@pytest.mark.asyncio
async def test_readme_ci_decision_command_runs_and_replays_with_recorded_reply(
    tmp_path: Path,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    blocks = FENCE.findall((ROOT / "README.md").read_text(encoding="utf-8"))
    (run,) = [
        code for kind, code in blocks if kind == "sh" and code.startswith("kora run ")
    ]
    (output,) = [code for kind, code in blocks if kind == "json"]
    lesson, team_inputs, recorded = check_examples(
        GUIDES / "ci-run.md", GUIDES / "ru/ci-run.md"
    )
    args = shlex.split(run.replace("\\\n", ""))
    (source,) = [code for kind, code in blocks if kind == "python"]
    graph = tmp_path / "graph.py"
    graph.write_text(source, encoding="utf-8")
    command = ["run", str(graph), *args[3:]]
    expected = {
        "next_action": "inspect_test",
        "quote": "AssertionError: expected ready, got pending",
    }
    answers = [json.dumps(expected)]

    async with (
        personal(storage_dir, api_capture, preparer, answers) as app,
        running_worker(app.service),
    ):
        saved = RunResult.model_validate_json(await app.cli(*command))
        replay = RunResult.model_validate_json(await app.cli(*command))
        (prompt,) = app.turns
        payload = json.loads(prompt.rsplit("\n", 1)[-1])

    assert lesson == run.strip()
    assert json.loads(team_inputs) == payload
    assert json.loads(recorded) == saved.output
    assert args[:3] == ["kora", "run", "graph.py"]
    assert replay == saved
    assert saved.node_path == "triage"
    assert saved.output == expected == json.loads(output)
    assert payload["job"] == "e2e-checkout"
    assert expected["quote"] in payload["log"]


@pytest.mark.asyncio
async def test_warehouse_guide_detects_a_wrong_destination_without_a_model(
    tmp_path: Path,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    blocks = check_examples(GUIDES / "improve.md", GUIDES / "ru/improve.md")
    source, run, read, assess = blocks[-4:]
    graph = tmp_path / "graph.py"
    graph.write_text(source, encoding="utf-8")
    publish = shlex.split(run)
    pipe, command = assess.split("|")
    body = shlex.split(pipe)

    async with (
        personal(storage_dir, api_capture, preparer, []) as app,
        running_worker(app.service),
    ):
        result = RunResult.model_validate_json(
            await app.cli("run", str(graph), *publish[3:])
        )
        events = RunEventPage.model_validate_json(
            await app.cli("events", result.run_id, "--json")
        )
        query = shlex.split(read.replace("run_ID", result.run_id))
        view = RunReview.model_validate_json(await app.cli(*query[1:]))
        submit = shlex.split(command.replace("run_ID", result.run_id))
        receipt = ReviewReceipt.model_validate_json(
            await app.cli(*submit[1:], stdin=body[2].encode())
        )

    assert publish[:3] == ["kora", "run", "graph.py"]
    assert body[:2] == ["printf", r"%s\n"]
    assert query[0] == submit[0] == "kora"
    assert not app.turns
    assert result.output == {"destination": "stock"}
    transitions = [
        item
        for item in reversed(events.items)
        if item.kind in {"node.queued", "attempt.claimed", "attempt.succeeded"}
    ]
    assert [item.kind for item in transitions] == [
        "node.queued",
        "attempt.claimed",
        "attempt.succeeded",
    ]
    assert {item.attempt_id for item in transitions} == {result.attempt_id}
    assert len({item.at for item in transitions}) == 1
    assert view.can_review
    assert view.version_id == result.graph_version_id
    assert view.outcomes == ("stock", "inspect", "return")
    assert receipt.entry is not None
    assert receipt.entry.assessment is not None
    assessment = receipt.entry.assessment
    assert assessment.attempt_id == result.attempt_id
    assert assessment.check == "fail"
    assert assessment.reason == "wrong_action"
    assert assessment.judge == "not_selected"


def tutorial_graph(page: str, directory: Path) -> Path:
    markdown = (GUIDES / f"{page}.md").read_text(encoding="utf-8")
    blocks = FENCE.findall(markdown)
    (source,) = [code for kind, code in blocks if kind == "python"]
    graph = directory / "graph.py"
    graph.write_text(source, encoding="utf-8")
    return graph


def run_commands(page: str, graph: Path) -> list[list[str]]:
    markdown = (GUIDES / f"{page}.md").read_text(encoding="utf-8")
    commands: list[list[str]] = []
    for kind, code in FENCE.findall(markdown):
        if kind == "sh" and code.startswith("kora run graph.py "):
            args = shlex.split(code.replace("\\\n", ""))
            commands.append(["run", str(graph), *args[3:]])
    return commands


@pytest.mark.asyncio
async def test_first_graph_starts_a_new_run_even_for_identical_input(
    tmp_path: Path,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    graph = tutorial_graph("first-graph", tmp_path)
    first, second = run_commands("first-graph", graph)
    (troubleshoot,) = run_commands("troubleshoot", graph)
    delivery = '{"topic":"delivery"}'
    answers = [delivery, delivery, '{"topic":"billing"}', delivery]

    async with (
        personal(storage_dir, api_capture, preparer, answers) as app,
        running_worker(app.service),
    ):
        saved = RunResult.model_validate_json(await app.cli(*first))
        repeated = RunResult.model_validate_json(await app.cli(*first))
        changed = RunResult.model_validate_json(await app.cli(*second))
        plain = await app.cli(*troubleshoot)

    assert len({saved.run_id, repeated.run_id, changed.run_id}) == 3
    assert (
        saved.graph_version_id == repeated.graph_version_id == changed.graph_version_id
    )
    assert saved.output == repeated.output == {"topic": "delivery"}
    assert changed.output == {"topic": "billing"}
    assert json.loads(plain) == {"topic": "delivery"}
    assert len(app.turns) == 4


@pytest.mark.asyncio
async def test_scripted_retry_recovers_the_saved_answer_without_another_turn(
    tmp_path: Path,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    graph = tutorial_graph("first-graph", tmp_path)
    (request,) = run_commands("runs", graph)
    answers = ['{"topic":"delivery"}']

    async with (
        personal(storage_dir, api_capture, preparer, answers) as app,
        running_worker(app.service),
    ):
        saved = RunResult.model_validate_json(await app.cli(*request))
        replay = RunResult.model_validate_json(await app.cli(*request))

    assert replay == saved
    assert saved.output == {"topic": "delivery"}
    assert len(app.turns) == 1


@pytest.mark.asyncio
async def test_branch_tutorial_joins_both_choices_after_one_agent_turn_each(
    tmp_path: Path,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    graph = tutorial_graph("graphs", tmp_path)
    single, multiple = run_commands("graphs", graph)
    answers = [json.dumps({"ids": ids}) for ids in (["T-101"], ["T-201", "T-202"])]

    async with (
        personal(storage_dir, api_capture, preparer, answers) as app,
        running_worker(app.service),
    ):
        match = RunResult.model_validate_json(await app.cli(*single))
        ambiguous = RunResult.model_validate_json(await app.cli(*multiple))

    assert match.node_path == ambiguous.node_path == "audit"
    assert match.output == {"action": "link"}
    assert ambiguous.output == {"action": "review"}
    assert len(app.turns) == 2
