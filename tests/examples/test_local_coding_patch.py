import asyncio
import os
import shutil
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest

from kora.plugins.vcs.git.personal import MAX_PATCH_BYTES, PersonalRepository
from tests.plugins.vcs.git_support import git, seeded_environment

SCRIPT = Path(__file__).resolve().parents[2] / "examples/local-coding/verify_patch.py"
ATTEMPT = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
PUBLIC_ID = "att_" + ATTEMPT


def run(home: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    env = seeded_environment(home)
    env.update(
        GIT_DIR=str(home / "freight/.git"),
        GIT_WORK_TREE=str(home / "freight"),
        GIT_INDEX_FILE=str(home / "freight/.git/index"),
        GIT_OBJECT_DIRECTORY=str(home / "freight/.git/objects"),
        GIT_TRACE=str(home / "trace"),
    )
    return subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), *args],
        cwd=home,
        env=env,
        capture_output=True,
        timeout=45,
    )


def snapshot(home: Path) -> dict[Path, bytes | None]:
    return {
        path: path.read_bytes() if path.is_file() else None for path in home.rglob("*")
    }


def freight(home: Path, fmt: str = "sha1") -> Path:
    source = home / "freight"
    git(home, "init", f"--object-format={fmt}", str(source))
    (source / "rates.csv").write_text("zone,cents\nI,400\n")
    (source / "retired.csv").write_text("III,500\n")
    git(home, "add", ".", cwd=source)
    git(home, "commit", "-m", "Set freight rates", cwd=source)
    return source


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("empty", "fmt"), [(False, "sha1"), (True, "sha1"), (False, "sha256")]
)
async def test_operators_reproduce_the_saved_tree_without_editing_either_copy(
    tmp_path: Path, empty: bool, fmt: str
) -> None:
    home = tmp_path.resolve()
    source = freight(home, fmt)
    deadline = asyncio.get_running_loop().time() + 30
    stop = asyncio.Event()
    repo = await PersonalRepository.from_head(source, home / "attempts", deadline)
    root = await repo.checkout(ATTEMPT, deadline=deadline, stop=stop)
    if not empty:
        (root / "rates.csv").write_text("zone,cents\nI,460\n")
        (root / "retired.csv").unlink()
        (root / "zones.bin").write_bytes(b"private\x00region index")
    await repo.save_patch(root, deadline=deadline, stop=stop)
    git(home, "add", "-A", cwd=root)
    tree = git(home, "write-tree", cwd=root)
    sender, receiver = home / "sender", home / "receiver"
    for checkout in (sender, receiver):
        git(home, "clone", "--local", "--no-hardlinks", str(source), str(checkout))
        (checkout / "rates.csv").write_text("staged local rates")
        git(home, "add", "rates.csv", cwd=checkout)
        (checkout / "rates.csv").write_text("unsaved local rates")
    patch = root.with_suffix(".patch")
    inbox = home / "inbox"
    inbox.mkdir(mode=0o700)
    shutil.copy(patch, inbox)
    digest = sha256(patch.read_bytes()).hexdigest()
    before = snapshot(home)

    first = run(
        home, "inspect", PUBLIC_ID, repo.project.rev, str(sender), str(repo.parent)
    )
    second = run(
        home, "verify", PUBLIC_ID, repo.project.rev, str(receiver), str(inbox), digest
    )

    status = "Empty patch, no changes" if empty else "Patch applies"
    assert first.returncode == second.returncode == 0
    assert first.stderr == second.stderr == b""
    assert (
        first.stdout
        == second.stdout
        == f"{status}\nSHA-256 {digest}\nTree {tree}\n".encode()
    )
    assert snapshot(home) == before


@pytest.mark.parametrize(
    "case",
    [
        "stale",
        "wrong_attempt",
        "bad_id",
        "missing_digest",
        "short_commit",
        "changed",
        "inapplicable",
        "symlink",
        "hardlink",
        "shared",
        "shared_dir",
        "oversize",
        "fifo",
    ],
)
def test_recipient_refuses_unverified_input_privately(
    tmp_path: Path, case: str
) -> None:
    home = tmp_path.resolve()
    source = freight(home)
    revision = git(home, "rev-parse", "HEAD", cwd=source)
    receiver = home / "receiver"
    git(home, "clone", "--local", "--no-hardlinks", str(source), str(receiver))
    inbox = home / "private"
    inbox.mkdir(mode=0o700)
    patch = inbox / f"kora-{ATTEMPT}.patch"
    patch.write_bytes(
        b"--- a/rates.csv\n+++ b/rates.csv\n@@ -1,2 +1,2 @@\n"
        b" zone,cents\n-I,400\n+I,401\n"
    )
    patch.chmod(0o600)
    args = ["verify", PUBLIC_ID, revision, str(receiver), str(inbox)]
    digest = sha256(patch.read_bytes()).hexdigest()
    if case == "stale":
        git(home, "commit", "--allow-empty", "-m", "Different base", cwd=receiver)
    elif case == "wrong_attempt":
        args[1] = "att_" + "0" * 26
    elif case == "bad_id":
        args[1] = ATTEMPT
    elif case == "short_commit":
        args[2] = revision[:12]
    elif case == "changed":
        patch.write_bytes(patch.read_bytes().replace(b"401", b"402"))
    elif case == "inapplicable":
        patch.write_bytes(
            b"--- a/tariffs.csv\n+++ b/tariffs.csv\n@@ -1 +1 @@\n-x\n+y\n"
        )
        digest = sha256(patch.read_bytes()).hexdigest()
    elif case == "symlink":
        target = patch.rename(home / "private-file")
        patch.symlink_to(target)
    elif case == "hardlink":
        (home / "duplicate").hardlink_to(patch)
    elif case == "shared_dir":
        inbox.chmod(0o755)
    elif case == "shared":
        patch.chmod(0o644)
    elif case == "oversize":
        with patch.open("wb") as stream:
            stream.truncate(MAX_PATCH_BYTES + 1)
        digest = sha256(patch.read_bytes()).hexdigest()
    elif case == "fifo":
        patch.unlink()
        os.mkfifo(patch, 0o600)
    if case != "missing_digest":
        args.append(digest)
    before = snapshot(home)

    result = run(home, *args)

    assert result.returncode == 1
    assert result.stdout == b""
    assert 0 < len(result.stderr) < 200
    assert b"tariffs" not in result.stderr
    assert os.fsencode(home) not in result.stderr
    if case == "stale":
        assert (
            result.stderr == b"Checkout root or HEAD differs from the requested base.\n"
        )
    if case == "changed":
        assert result.stderr == b"Patch SHA-256 mismatch.\n"
    assert snapshot(home) == before
