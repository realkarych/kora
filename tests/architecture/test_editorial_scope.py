import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci.editorial_scope import MAX_DOCUMENT_BYTES, git, verification_scope

CLASSIFIER = Path(__file__).resolve().parents[2] / "scripts/ci/editorial_scope.py"


def commit(root: Path) -> str:
    git(root, "add", "-A")
    git(root, "commit", "-m", "fixture")
    return git(root, "rev-parse", "HEAD").decode().strip()


def document(root: Path, text: str) -> tuple[Path, str]:
    root.mkdir()
    git(root, "init", "--initial-branch=master")
    git(root, "config", "user.name", "Fixture")
    git(root, "config", "user.email", "fixture@example.invalid")
    path = root / "README.md"
    path.write_text(text)
    return path, commit(root)


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        (
            "Plain prose with\na wrapped line.\n",
            "Plain prose with a\nwrapped line.\n",
            True,
        ),
        ("Plain prose.\n", "Plain prose.\n\n", True),
        ("The operation must stop.\n", "The operation may stop.\n", False),
        (
            "```sh\nkora compile graph.py --format json >graph.json\n```\n",
            "```sh\nkora compile graph.py --format json '>' graph.json\n```\n",
            False,
        ),
        (
            "Inspect a\nrun.\n\n```sh\nkora runs --graph feedback\n```\n",
            "Inspect a run.\n\n```sh\nkora runs --graph feedback\n```\n",
            False,
        ),
        ("```python\nvalue = 1\n```\n", "```python\nvalue = 2\n```\n", False),
        ("[guide](one.md)\n", "[guide](two.md)\n", False),
        ("A paragraph.\n", "A paragraph.  \n", False),
        ("-\tfirst\n-\tsecond\n", "- first - second\n", False),
        ("- first - second\n", "-\tfirst\n-\tsecond\n", False),
        ("1.\tfirst\n2.\tsecond\n", "1. first 2. second\n", False),
        ("1. first 2. second\n", "1.\tfirst\n2.\tsecond\n", False),
        ("Heading\r===", "Heading ===", False),
        ("Heading ===", "Heading\r===", False),
        ("Heading\n---\n", "Heading ---\n", False),
        ("Heading ===\n", "Heading\n===\n", False),
        ("```text\nword\n", "```text\nword\n\n", False),
        (
            "```text\n\nword one\nword two\n\n```\n",
            "```text\n\nword one word two\n\n```\n",
            False,
        ),
        (
            "<div>\n\nword one\nword two\n\n</div>\n",
            "<div>\n\nword one word two\n\n</div>\n",
            False,
        ),
    ],
)
def test_editorial_scope_requires_unchanged_content(
    tmp_path: Path, before: str, after: str, expected: bool
) -> None:
    root = tmp_path / "repository"
    path, base = document(root, before)
    path.write_text(after)
    head = commit(root)

    classified = verification_scope(root, base, head)

    assert classified == ("docs" if expected else "full")


@pytest.mark.parametrize(
    "change",
    ["contract", "code", "classifier", "rename", "delete", "executable", "symlink"],
)
def test_uncertain_or_structural_changes_require_full_ci(
    tmp_path: Path, change: str
) -> None:
    root = tmp_path / "repository"
    path, base = document(root, "Plain prose.\n")
    if change in {"contract", "code", "classifier"}:
        name = {
            "contract": "design/example.md",
            "code": "example.py",
            "classifier": "scripts/ci/editorial_scope.py",
        }[change]
        destination = root / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text("changed\n")
    elif change == "rename":
        path.rename(root / "RENAMED.md")
    elif change == "delete":
        path.unlink()
    elif change == "executable":
        path.chmod(0o755)
    else:
        path.unlink()
        path.symlink_to("untrusted.md")
    head = commit(root)

    classified = verification_scope(root, base, head)

    assert classified == "full"


def test_missing_base_defaults_to_full_ci(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    _, head = document(root, "Plain prose.\n")

    with pytest.raises(subprocess.CalledProcessError):
        verification_scope(root, "f" * 40, head)


def scope_output(root: Path, base: str, head: str, event: str) -> str:
    output = root.parent / "scope"
    output.write_bytes(b"")
    subprocess.run(
        [sys.executable, "-I", str(CLASSIFIER)],
        cwd=root,
        env={
            **os.environ,
            "KORA_EVENT_NAME": event,
            "KORA_BASE_REVISION": base,
            "KORA_HEAD_REVISION": head,
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        check=True,
        timeout=30,
    )
    return output.read_text()


def test_markdown_pr_uses_verified_commits_and_keeps_other_events_full(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repository"
    document(root, "Read me.\n")
    paths = [
        root / "AGENTS.md",
        root / "design/README.md",
        root / "design/interfaces.md",
        root / "design/console.md",
        root / "design/execution.md",
    ]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("Original.\n")
    base = commit(root)
    for path in paths:
        path.write_text("# New heading\n\n[Guide](guide.md)\n")
    head = commit(root)
    paths[0].write_bytes(b"dirty\0checkout")

    outputs = {
        event: scope_output(root, base, head, event)
        for event in ("pull_request", "push", "schedule", "workflow_dispatch", "")
    }

    assert outputs.pop("pull_request") == "full=false\ncomponent=docs\n"
    assert set(outputs.values()) == {"full=true\n"}


@pytest.mark.parametrize(
    "name",
    [
        "design/architecture.md",
        "design/graph.md",
        "design/trust.md",
        "docs/decisions/0026-package-layers.md",
        "docs/src/content/docs/first-graph.md",
        "docs/src/content/docs/graphs.md",
        "docs/src/content/docs/runs.md",
        "docs/src/content/docs/troubleshoot.md",
        "docs/src/content/docs/ru/first-graph.md",
        "docs/src/content/docs/ru/graphs.md",
        "docs/src/content/docs/ru/runs.md",
        "docs/src/content/docs/ru/troubleshoot.md",
        "knowledge/architecture/current.md",
        "knowledge/architecture/detailed.md",
        "knowledge/specs/ir.md",
        "knowledge/specs/protocols.md",
        "knowledge/specs/artifacts/Example.md",
        "knowledge/specs/examples/Example.md",
        "src/kora/input.md",
        "tests/cel/conformance/README.md",
        ".github/pull_request_template.md",
        ".github/workflows/ci.yml",
        "scripts/ci/editorial_scope.py",
        "design/script.py",
        "design/strange\nname.md",
        "docs/script.py",
        "docs/strange\nname.md",
    ],
)
def test_one_ineligible_edit_requires_full_ci(tmp_path: Path, name: str) -> None:
    root = tmp_path / "repository"
    document(root, "Read me.\n")
    allowed = root / "AGENTS.md"
    other = root / name
    other.parent.mkdir(parents=True, exist_ok=True)
    allowed.write_text("Before\n")
    other.write_text("Before\n")
    base = commit(root)
    allowed.write_text("After\n")
    other.write_text("After\n")
    head = commit(root)

    result = verification_scope(root, base, head)

    assert result == "full"


@pytest.mark.parametrize(
    "content",
    [
        b"see ir.schema.json#/$defs/Example",
        b"text\0data",
        b"\xff",
        b"x" * (MAX_DOCUMENT_BYTES + 1),
    ],
    ids=["schema", "binary", "encoding", "size"],
)
def test_both_document_blobs_must_qualify(tmp_path: Path, content: bytes) -> None:
    root = tmp_path / "repository"
    document(root, "Read me.\n")
    path = root / "design/guide.md"
    path.parent.mkdir()
    path.write_text("Guide\n")
    base = commit(root)
    path.write_bytes(content)
    changed = commit(root)
    path.write_text("Revised\n")
    revised = commit(root)

    introduced = scope_output(root, base, changed, "pull_request")
    removed = scope_output(root, changed, revised, "pull_request")

    assert introduced == removed == "full=true\n"


def test_unverified_git_inputs_cannot_reduce_ci(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    path, _ = document(root, "Initial.\n")
    path.write_text("First line\nsecond line.\n")
    base = commit(root)
    path.write_text("First line second line.\n")
    head = commit(root)
    tree = git(root, "rev-parse", "HEAD^{tree}").decode().strip()
    shallow = tmp_path / "shallow"
    git(root, "clone", "--no-local", "--depth=2", ".", str(shallow))

    complete = scope_output(root, base, head, "pull_request")
    shallow_base = git(shallow, "merge-base", base, head).decode().strip()
    results = [
        scope_output(root, revision, head, "pull_request")
        for revision in ("", "f" * 40, head, tree)
    ]
    results.append(scope_output(root, head, base, "pull_request"))
    results.append(scope_output(shallow, base, head, "pull_request"))

    assert complete == "full=false\ncomponent=docs\n"
    assert shallow_base == base
    assert set(results) == {"full=true\n"}


def test_gitlink_change_cannot_hide_behind_a_document_edit(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    path, initial = document(root, "Two\nwords\n")
    git(root, "update-index", "--add", "--cacheinfo", f"160000,{initial},design/ref.md")
    git(root, "commit", "-m", "record gitlink")
    base = git(root, "rev-parse", "HEAD").decode().strip()
    git(root, "config", "diff.ignoreSubmodules", "all")
    path.write_text("Two words\n")
    git(root, "add", "README.md")
    git(root, "update-index", "--cacheinfo", f"160000,{base},design/ref.md")
    git(root, "commit", "-m", "update both")
    head = git(root, "rev-parse", "HEAD").decode().strip()

    result = verification_scope(root, base, head)

    assert result == "full"


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        (["web/src/App.tsx", "web/src/index.css"], "console"),
        (["web/tests/browser/run.ts"], "full"),
        (["web/tests/browser/resource-probe.ts"], "full"),
        (["web/tests/browser/ownership-probe.ts"], "full"),
        (["web/tests/browser/ownership.ts"], "full"),
        (["web/tests/browser/run-events-api.ts"], "full"),
        (
            [
                "tests/cli/test_trigger_command.py",
                "tests/cli/test_trigger_parameters.py",
                "tests/api/test_trigger_parameters.py",
                "tests/mcp/test_stdio_trigger.py",
            ],
            "commands",
        ),
        (["tests/api/test_trigger_parameters.py"], "commands"),
        (["tests/mcp/test_stdio_trigger.py"], "commands"),
        (["tests/api/test_parity.py"], "full"),
        (["tests/api/test_trigger_parameters.py", "web/src/main.tsx"], "full"),
        (
            ["src/kora/cli/parameters.py", "tests/cli/test_trigger_parameters.py"],
            "full",
        ),
        (["src/kora/cli/open_console.py"], "console"),
        (["web/src/main.tsx", "src/kora/cli/parameters.py"], "full"),
        (["web/src/main.tsx", "scripts/ci/editorial_scope.py"], "full"),
        (["web/src/main.tsx", "web/src/api/client.ts"], "full"),
        (["tests/mcp/test_stdio_deploy.py"], "full"),
        (["src/kora/db/queries.py"], "full"),
        (["src/kora/cli/graphs.py"], "full"),
        (["tests/conftest.py"], "full"),
        (["scripts/ci/lane_plan.py"], "full"),
        (["web/src/odd\nname.ts"], "full"),
    ],
)
def test_focused_selection_requires_one_known_component(
    tmp_path: Path, files: list[str], expected: str
) -> None:
    root = tmp_path / "repository"
    document(root, "Example.\n")
    for name in files:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("original\n")
    base = commit(root)
    for name in files:
        (root / name).write_text("changed\n")
    head = commit(root)

    result = scope_output(root, base, head, "pull_request")
    other = {
        scope_output(root, base, head, event)
        for event in ("push", "schedule", "workflow_dispatch")
    }

    assert result == (
        "full=true\n" if expected == "full" else f"full=false\ncomponent={expected}\n"
    )
    assert other == {"full=true\n"}
