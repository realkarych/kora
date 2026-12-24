import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from scripts.ci.secret_scan import (
    FINDINGS,
    SCANNER,
    cached_archive,
    executable,
    git,
    history_fingerprints,
    scan,
    scan_command,
)


def commit(repository: Path, content: str) -> str:
    (repository / "value.txt").write_text(content)
    git(repository, "add", ".")
    git(repository, "commit", "-m", "fixture")
    return git(repository, "rev-parse", "HEAD")


def repository(root: Path) -> Path:
    root.mkdir()
    git(root, "init", "--initial-branch=master")
    git(root, "config", "user.name", "Fixture")
    git(root, "config", "user.email", "fixture@example.invalid")
    return root


def findings(
    scanner: Path, root: Path, scope: str, output: Path, ignore: Path | None = None
) -> set[str]:
    arguments = scan_command(scanner, root, scope)
    if ignore is not None:
        arguments.append(f"--gitleaks-ignore-path={ignore}")
    result = subprocess.run(
        [
            *arguments,
            "--report-format=json",
            f"--report-path={output}",
        ],
        check=False,
        capture_output=True,
        timeout=30,
    )
    if result.returncode not in {0, FINDINGS} or not output.is_file():
        raise ValueError("scanner integration failed to produce findings")
    decoded: object = json.loads(output.read_bytes())
    if not isinstance(decoded, list):
        raise ValueError("invalid scanner integration report")
    commits: set[str] = set()
    for item in cast(list[object], decoded):
        if not isinstance(item, dict):
            raise ValueError("invalid scanner finding")
        value: object = cast(dict[str, object], item).get("Commit")
        if not isinstance(value, str):
            raise ValueError("missing finding revision")
        commits.add(value)
    if bool(commits) != (result.returncode == FINDINGS):
        raise ValueError("scanner result and findings disagree")
    return commits


def verify_history_exceptions(scanner: Path, temporary: Path) -> None:
    root = repository(temporary / "repeated")
    base = commit(root, "base")
    content = "\n\nSourcegraph revision " + "0123456789abcdef" * 2 + "12345678\n"
    original = commit(root, content)
    commit(root, "removed")
    repeated = commit(root, content)
    found = temporary / "repeated.json"
    if findings(scanner, root, "--all", found) != {original, repeated}:
        raise ValueError("scanner omitted an unfiltered revision")
    fingerprints = history_fingerprints(
        root, f"{original}:value.txt", hashlib.sha256(content.encode()).hexdigest()
    )
    ignore = temporary / ".gitleaksignore"
    ignore.write_text("\n".join(fingerprints) + "\n")
    if findings(scanner, root, "--all", found, ignore) != {repeated}:
        raise ValueError("scanner did not isolate the historical fingerprint")
    if scan(scanner, root, f"{base}..{original}") != FINDINGS:
        raise ValueError("scanner ignored a revision in an incoming range")


def verify_histories(scanner: Path, temporary: Path) -> None:
    verify_history_exceptions(scanner, temporary)
    token = "gh" + "p_" + "9wA6cR4uF8pN2kV5zM7bD3sQ1tJ0xH6gL4eY"
    root = repository(temporary / "long")
    base = commit(root, "base")
    for index in range(35):
        commit(root, f"main-{index}")
    git(root, "checkout", "-b", "side")
    side = commit(root, f"fixture_token = {token}")
    commit(root, "main-34")
    git(root, "checkout", "master")
    git(root, "merge", "--no-ff", "side", "-m", "merge")
    head = commit(root, f"head_token = {token}")
    observed = findings(scanner, root, f"{base}..{head}", temporary / "long.json")
    if not {side, head} <= observed:
        raise ValueError("scanner omitted side history or actual head")
    root = repository(temporary / "merge")
    base = commit(root, "base")
    git(root, "checkout", "-b", "side")
    commit(root, "side")
    git(root, "checkout", "master")
    commit(root, "main")
    result = subprocess.run(
        ["/usr/bin/git", "-C", str(root), "merge", "side"],
        check=False,
        capture_output=True,
        timeout=30,
    )
    if result.returncode == 0:
        raise ValueError("merge fixture did not conflict")
    head = commit(root, f"merge_token = {token}")
    if head not in findings(scanner, root, f"{base}..{head}", temporary / "merge.json"):
        raise ValueError("scanner omitted merge-resolution content")
    if scan(scanner, root, f"{base}..{head}") != FINDINGS:
        raise ValueError("scanner did not distinguish a match")
    root = repository(temporary / "clean")
    base = commit(root, "base")
    head = commit(root, "clean")
    if findings(scanner, root, f"{base}..{head}", temporary / "clean.json"):
        raise ValueError("clean fixture produced a finding")
    if scan(scanner, root, f"{base}..{head}") != 0:
        raise ValueError("scanner refused the clean range")
    if scan(scanner, root, "missing-revision") in (0, FINDINGS):
        raise ValueError("scanner did not distinguish a Git error")


def main() -> None:
    archive = cached_archive(
        Path(os.environ["RUNNER_TOOL_CACHE"]) / "kora-gitleaks-8.30.1", SCANNER
    )
    with TemporaryDirectory(prefix="kora-secret-scan-probe-") as directory:
        temporary = Path(directory)
        scanner = executable(archive, temporary, SCANNER)
        verify_histories(scanner, temporary)
    sys.stdout.write(
        json.dumps(
            {
                "status": "passed",
                "cases": [
                    "history-over30",
                    "deleted-side-content",
                    "actual-head",
                    "merge-resolution",
                    "clean-range",
                    "missing-revision",
                    "commit-specific-fingerprint",
                    "unfiltered-incoming-range",
                ],
            }
        )
    )


if __name__ == "__main__":
    main()
