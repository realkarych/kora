import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci.editorial_scope import git
from scripts.ci.merge_base import check_base

VIEW = "web/src/RunPage.tsx"
MASTER = "refs/remotes/origin/master"


def commit(root: Path, path: str, body: str) -> str:
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(body)
    git(root, "add", "-A")
    git(root, "commit", "-m", "fixture")
    return git(root, "rev-parse", "HEAD").decode().strip()


@pytest.fixture
def original(tmp_path: Path) -> str:
    git(tmp_path, "init", "--initial-branch=master")
    git(tmp_path, "config", "user.name", "Fixture")
    git(tmp_path, "config", "user.email", "fixture@example.invalid")
    base = commit(tmp_path, VIEW, "original")
    git(tmp_path, "update-ref", MASTER, base)
    return base


def test_current_head_can_change_critical_code(tmp_path: Path, original: str) -> None:
    head = commit(tmp_path, "src/kora/db/tables.py", "tables")

    result = check_base(tmp_path, original, head)

    assert result == "current"


@pytest.mark.parametrize(
    ("proposed", "landed", "expected"),
    [
        (VIEW, "tests/cli/test_help.py", "review independence"),
        (VIEW, "src/kora/scheduler/loop.py", "review independence"),
        (VIEW, VIEW, "update"),
        (VIEW, "web/src/runpage.tsx", "update"),
        ("web/src/api/runResult.ts", "README.md", "update"),
        ("src/kora/db/tables.py", "README.md", "update"),
        ("src/kora/engine/admission.py", "README.md", "update"),
        ("tests/architecture/test_policy.py", "README.md", "update"),
        (VIEW, ".github/workflows/ci.yml", "update"),
        (VIEW, "scripts/ci/merge_base.py", "update"),
        (VIEW, "uv.lock", "update"),
        (VIEW, "unknown", "update"),
        ("unknown", VIEW, "update"),
    ],
)
def test_diverged_branches(
    tmp_path: Path, original: str, proposed: str, landed: str, expected: str
) -> None:
    head = commit(tmp_path, proposed, "proposed")
    git(tmp_path, "checkout", "--detach", original)
    current = commit(tmp_path, landed, "merged")
    git(tmp_path, "update-ref", MASTER, current)

    result = check_base(tmp_path, current, head)

    assert result == expected


def test_rename_retains_old_path_for_overlap(tmp_path: Path, original: str) -> None:
    target = "web/src/RunView.tsx"
    (tmp_path / VIEW).rename(tmp_path / target)
    head = commit(tmp_path, target, "original")
    git(tmp_path, "checkout", "--detach", original)
    current = commit(tmp_path, VIEW, "edited")
    git(tmp_path, "update-ref", MASTER, current)

    result = check_base(tmp_path, current, head)

    assert result == "update"


def test_new_executable_on_master_requires_refresh(
    tmp_path: Path, original: str
) -> None:
    head = commit(tmp_path, VIEW, "proposed")
    git(tmp_path, "checkout", "--detach", original)
    git(tmp_path, "config", "core.filemode", "true")
    command = tmp_path / "examples" / "check.sh"
    command.parent.mkdir()
    command.touch(mode=0o755)
    current = commit(tmp_path, "examples/check.sh", "exit 0")
    git(tmp_path, "update-ref", MASTER, current)

    result = check_base(tmp_path, current, head)

    assert result == "update"


def test_cli_never_approves_independence(tmp_path: Path, original: str) -> None:
    head = commit(tmp_path, VIEW, "proposed")
    git(tmp_path, "checkout", "--detach", original)
    current = commit(tmp_path, "tests/cli/test_help.py", "merged")
    git(tmp_path, "update-ref", MASTER, current)

    result = subprocess.run(
        [sys.executable, "-m", "scripts.ci.merge_base", current, head],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])},
        capture_output=True,
        check=False,
        timeout=30,
    )

    assert result.returncode == 2
    assert result.stdout == b"review independence\n"
    assert not result.stderr


def test_refuse_unverified_revisions(tmp_path: Path, original: str) -> None:
    head = commit(tmp_path, VIEW, "edited")
    blob = git(tmp_path, "rev-parse", f"HEAD:{VIEW}").decode().strip()
    git(tmp_path, "update-ref", MASTER, head)

    with pytest.raises(ValueError, match="master changed"):
        check_base(tmp_path, original, head)
    with pytest.raises(ValueError, match="expected a full commit ID"):
        check_base(tmp_path, head, blob)
    with pytest.raises(ValueError, match="expected a full commit ID"):
        check_base(tmp_path, head, "HEAD")
    with pytest.raises(ValueError, match="distinct PR head"):
        check_base(tmp_path, head, original)
