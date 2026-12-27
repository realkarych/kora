import json
import shlex
from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.models.run_result import RunResult
from scripts.ci.check_docs import FENCE
from tests.api.deployment_cases import preparer
from tests.api.personal_mcp import running_worker
from tests.api.support import api_capture, storage_dir
from tests.api.test_readme_examples import personal

__all__ = ["api_capture", "preparer", "storage_dir"]

ROOT = Path(__file__).resolve().parents[2]
GUIDES = ROOT / "docs/src/content/docs"


def test_readme_shows_the_first_tutorial_graph() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    tutorial = (GUIDES / "first-graph.md").read_text(encoding="utf-8")

    (example,) = [code for kind, code in FENCE.findall(readme) if kind == "python"]
    (graph,) = [code for kind, code in FENCE.findall(tutorial) if kind == "python"]

    assert example == graph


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
