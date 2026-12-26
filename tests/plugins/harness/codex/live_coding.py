import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from kora.models.graphs import DeployResponse
from kora.models.run_events import RunEventPage
from kora.models.run_result import RunResult
from kora.models.runs import AcceptedRun

if __package__ is None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from tests.plugins.harness.codex.live_graph import cli, environment, serving

ROOT = Path(__file__).resolve().parents[4]
PLACEHOLDER = "0123456789abcdef0123456789abcdef01234567"
ANSWER = "def total(a, b):\n    return a - b\n"
TEST = "from answer import total\nassert total(2, 3) == 5\n"
SKILL = """---
name: qa-check
description: Validate the toy arithmetic fix.
---
Run python3 -m py_compile answer.py and python3 test_answer.py.
When both pass, create qa.txt containing TANGERINE followed by a newline.
"""


def git(project: Path, *args: str) -> str:
    result = subprocess.run(
        ("/usr/bin/git", *args),
        cwd=project,
        env={
            "PATH": os.defpath,
            "HOME": str(project),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        },
        check=True,
        timeout=30,
        capture_output=True,
    )
    return result.stdout.decode().strip()


def prepare(project: Path) -> str:
    skill = project / ".agents/skills/qa-check/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(SKILL)
    (project / "answer.py").write_text(ANSWER)
    (project / "test_answer.py").write_text(TEST)
    (project / "AGENTS.md").write_text(
        "Stay inside this practice project. Do not commit, push or read secrets.\n"
    )
    (project / ".gitignore").write_text("__pycache__/\n")
    shutil.copyfile(
        ROOT / "docs/public/screens/launch-light.png", project / "sample.png"
    )
    git(project, "init")
    git(project, "add", ".")
    git(project, "commit", "-m", "Practice project")
    return git(project, "rev-parse", "HEAD")


def run(directory: Path, env: dict[str, str], version: str) -> RunResult:
    start = AcceptedRun.model_validate(
        cli(directory, env, "trigger", "repair", "--graph-version", version, "--json")
    )
    deadline = time.monotonic() + 930
    while time.monotonic() < deadline:
        events = RunEventPage.model_validate(
            cli(directory, env, "events", start.run_id, "--json")
        )
        if any(item.kind == "run.failed" for item in events.items):
            raise RuntimeError(f"failed run {start.run_id}")
        if any(item.kind == "run.succeeded" for item in events.items):
            return RunResult.model_validate(
                cli(directory, env, "result", start.run_id, "--json")
            )
        time.sleep(1)
    raise RuntimeError("no terminal event")


def main() -> None:
    arguments = sys.argv[1:]
    pi = arguments[:1] == ["--pi"]
    if pi:
        arguments = arguments[1:]
    if len(arguments) != 2:
        raise SystemExit("Expected [--pi] EXECUTABLE NEW_STATE_DIRECTORY.")
    os.umask(0o077)
    executable = Path(arguments[0]).absolute()
    directory = Path(arguments[1]).resolve()
    directory.mkdir(mode=0o700)
    project = Path(tempfile.mkdtemp(prefix="coding-check-", dir=directory))
    revision = prepare(project)
    mapping = json.dumps({"demo": {"path": str(project), "rev": revision}})
    source = (ROOT / "examples/local-coding/graph.py").read_text()
    if pi:
        source = source.replace("harness=Harness.CODEX", "harness=Harness.PI")
    graph = directory / "graph.py"
    graph.write_text(source.replace(PLACEHOLDER, revision))
    compiled = cli(directory, environment(), "compile", str(graph), "--format", "json")
    document = directory / "repair.json"
    document.write_text(json.dumps(compiled))

    with serving(directory, executable, restart=False, pi=pi, coding=mapping) as env:
        release = DeployResponse.model_validate(
            cli(directory, env, "deploy", str(document), "--json")
        )
        result = run(directory, env, release.graph_version_id)
    with serving(directory, executable, restart=True, pi=pi) as env:
        saved = RunResult.model_validate(
            cli(directory, env, "result", result.run_id, "--json")
        )
    worktree = (
        Path.home() / "src/worktrees" / project.name / ("kora-" + result.attempt_id[4:])
    )
    if (
        saved != result
        or result.graph_version_id != release.graph_version_id
        or result.output
        != {"button": "Start run", "title": "Example Domain", "tested": True}
        or not result.usage
        or any(row.billing_class != "subscription" for row in result.usage)
        or (project / "answer.py").read_text() != ANSWER
        or (worktree / "test_answer.py").read_text() != TEST
        or (worktree / "qa.txt").read_text().strip() != "TANGERINE"
        or "a + b" not in (worktree / "answer.py").read_text()
        or git(project, "status", "--porcelain")
    ):
        raise RuntimeError("inconsistent coding result")
    git(project, "apply", "--check", str(worktree.with_suffix(".patch")))
    sys.stdout.write("Verified coding result, local patch and saved usage.\n")


if __name__ == "__main__":
    main()
