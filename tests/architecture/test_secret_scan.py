import hashlib
import io
import shlex
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from scripts.ci.secret_scan import (
    FINDINGS,
    MAX_REVIEW_BYTES,
    REVIEWED_BLOBS,
    Artifact,
    cached_archive,
    executable,
    git,
    history_fingerprints,
    log_options,
    scan,
    scan_command,
    scan_range,
)
from tests.support.secret_scan_probe import commit, repository


def test_secret_scan_separates_findings_from_tool_errors(tmp_path: Path) -> None:
    scanner = tmp_path / "scanner"

    command = scan_command(scanner, tmp_path, "--all")

    assert FINDINGS == 41
    assert command == [
        str(scanner),
        "git",
        str(tmp_path),
        "--redact=100",
        "--no-banner",
        "--log-level=error",
        "--exit-code=41",
        f"--log-opts={log_options('--all')}",
    ]


def pull_event(base: str, head: str) -> dict[str, object]:
    return {"pull_request": {"base": {"sha": base}, "head": {"sha": head}}}


def test_history_exceptions_pin_only_the_review_and_its_merge() -> None:
    path = "knowledge/reviews/architecture-critique-2026-10-16.md"

    pins = dict(REVIEWED_BLOBS)

    assert pins == {
        f"b07400b47a5f5213269ba9115554160c559d1034:{path}": (
            "bb078dbec5388ce1f6957afd6bfd3f2cbe8ae7d081c69639e3d15ac30d7f16c6"
        ),
        f"6e772e3cc04c8aa5c8fdcaa95657ad051ec2f4a6:{path}": (
            "759274e20dd203a977129be09501c75f6283c6efe3cf57239d3accce955b41cf"
        ),
    }


def test_history_fingerprints_require_the_exact_historical_bytes(
    tmp_path: Path,
) -> None:
    root = repository(tmp_path / "repository")
    original = commit(root, "fixture\n")
    changed = commit(root, "fixture")
    digest = hashlib.sha256(b"fixture\n").hexdigest()

    fingerprints = history_fingerprints(root, f"{original}:value.txt", digest)

    assert fingerprints == tuple(
        f"{original}:value.txt:sourcegraph-access-token:{line}"
        for line in (3, 319, 327, 337, 501)
    )
    with pytest.raises(ValueError, match="digest"):
        history_fingerprints(root, f"{changed}:value.txt", digest)


def test_full_scan_fails_closed_without_the_reviewed_history(tmp_path: Path) -> None:
    root = repository(tmp_path / "repository")
    commit(root, "unrelated")

    status = scan(tmp_path / "must-not-run", root, "--all")

    assert status == 1
    assert not (root / ".gitleaksignore").exists()


def test_oversized_historical_review_refuses_fingerprints(tmp_path: Path) -> None:
    root = repository(tmp_path / "repository")
    content = "x" * (MAX_REVIEW_BYTES + 1)
    head = commit(root, content)
    digest = hashlib.sha256(content.encode()).hexdigest()

    with pytest.raises(ValueError, match="bound"):
        history_fingerprints(root, f"{head}:value.txt", digest)


def test_secret_scan_refuses_an_additional_ignore_file(tmp_path: Path) -> None:
    root = repository(tmp_path / "repository")
    head = commit(root, "fixture")
    (root / ".gitleaksignore").write_text("value.txt:sourcegraph-access-token:3\n")

    status = scan(tmp_path / "must-not-run", root, head)

    assert status == 1


def test_scan_covers_long_history_and_deleted_side_branch_content(
    tmp_path: Path,
) -> None:
    root = repository(tmp_path / "repository")
    base = commit(root, "base")
    for index in range(35):
        commit(root, f"main-{index}")
    git(root, "checkout", "-b", "side")
    introduced = commit(root, "side-only-sensitive-fixture")
    commit(root, "main-34")
    git(root, "checkout", "master")
    git(root, "merge", "--no-ff", "side", "-m", "merge")
    head = commit(root, "actual-head-sensitive-fixture")

    scope = scan_range(root, "pull_request", pull_event(base, head))
    patches = git(root, "log", "-p", *shlex.split(log_options(scope)))

    assert scope.endswith(head)
    assert introduced in patches
    assert "side-only-sensitive-fixture" in patches
    assert "actual-head-sensitive-fixture" in patches
    assert int(git(root, "rev-list", "--count", scope)) > 30


def test_scan_includes_merge_resolution_changes(tmp_path: Path) -> None:
    root = repository(tmp_path / "repository")
    base = commit(root, "base")
    git(root, "checkout", "-b", "side")
    commit(root, "side")
    git(root, "checkout", "master")
    commit(root, "main")
    merge = subprocess.run(
        [shutil.which("git") or "/usr/bin/git", "-C", str(root), "merge", "side"],
        check=False,
        capture_output=True,
    )
    assert merge.returncode != 0
    head = commit(root, "merge-resolution-only-sensitive-fixture")

    scope = scan_range(root, "pull_request", pull_event(base, head))
    patches = git(root, "log", "-p", *shlex.split(log_options(scope)))

    assert "merge-resolution-only-sensitive-fixture" in patches


def test_scan_refuses_missing_or_synthetic_head(tmp_path: Path) -> None:
    root = repository(tmp_path / "repository")
    base = commit(root, "base")
    head = commit(root, "head")
    commit(root, "synthetic-merge")

    with pytest.raises(ValueError, match="actual pull request head"):
        scan_range(root, "pull_request", pull_event(base, head))
    with pytest.raises(subprocess.CalledProcessError):
        scan_range(
            root, "pull_request", pull_event("f" * 40, git(root, "rev-parse", "HEAD"))
        )


def test_initial_push_and_full_history_keep_complete_scope(tmp_path: Path) -> None:
    root = repository(tmp_path / "repository")
    head = commit(root, "head")

    scope = scan_range(root, "push", {"before": "0" * 40, "after": head})

    assert scope == head
    assert scan_range(root, "schedule", {}) == "--all"
    assert scan_range(root, "workflow_dispatch", {}) == "--all"


def archive_fixture(directory: Path) -> tuple[Path, Artifact]:
    binary = b"verified-fixture-executable"
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
        member = tarfile.TarInfo("gitleaks")
        member.size = len(binary)
        bundle.addfile(member, io.BytesIO(binary))
    path = directory / "gitleaks.tar.gz"
    path.write_bytes(buffer.getvalue())
    return path, Artifact(
        "https://example.invalid/scanner",
        hashlib.sha256(path.read_bytes()).hexdigest(),
        hashlib.sha256(binary).hexdigest(),
    )


def test_cached_archive_and_executable_are_verified_before_use(tmp_path: Path) -> None:
    archive, artifact = archive_fixture(tmp_path)
    output = tmp_path / "private"
    output.mkdir(mode=0o700)

    cached = cached_archive(tmp_path, artifact)
    program = executable(cached, output, artifact)

    assert cached == archive
    assert hashlib.sha256(program.read_bytes()).hexdigest() == artifact.binary_digest
    assert program.stat().st_mode & 0o777 == 0o700
    archive.write_bytes(b"changed-cache")
    with pytest.raises(ValueError, match="digest mismatch"):
        cached_archive(tmp_path, artifact)


@pytest.mark.parametrize("missing", [True, False])
def test_missing_or_wrong_binary_pin_refuses_execution(
    tmp_path: Path, missing: bool
) -> None:
    archive, original = archive_fixture(tmp_path)
    artifact = Artifact(
        original.url, original.archive_digest, "" if missing else "f" * 64
    )
    output = tmp_path / "private"
    output.mkdir(mode=0o700)

    with pytest.raises(ValueError, match="digest"):
        executable(archive, output, artifact)

    assert not (output / "gitleaks").exists()
