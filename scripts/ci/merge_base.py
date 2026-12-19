from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from scripts.ci.editorial_scope import CONSOLE_FILE, SHA, git

VIEW_TEST = re.compile(r"web/tests/browser/(?:run|inbox|graph|session)[a-z0-9_-]*\.ts")
TEST = re.compile(r"tests/(?:cli|client|browser)/test_[a-z0-9_]+\.py")
VIEW_SUPPORT = {
    "README.md",
    "design/console.md",
    "tests/api/console_browser_fixture.py",
}


def independent_candidate(path: str) -> bool:
    return (
        path in VIEW_SUPPORT
        or CONSOLE_FILE.fullmatch(path) is not None
        or VIEW_TEST.fullmatch(path) is not None
        or TEST.fullmatch(path) is not None
    )


def permits_review(path: str) -> bool:
    if path.startswith("design/"):
        return path not in {"design/contributing.md", "design/trust.md"}
    if path.startswith("tests/") and not path.startswith("tests/architecture/"):
        return path.rsplit("/", 1)[-1].startswith("test_") or path in VIEW_SUPPORT
    return independent_candidate(path) or path.startswith(("src/kora/", "examples/"))


def changed_paths(repository: Path, start: str, end: str) -> set[str] | None:
    raw = git(
        repository,
        "diff",
        "--raw",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        "--ignore-submodules=none",
        "-z",
        start,
        end,
        "--",
    )
    changes = raw.decode().split("\0")
    if changes.pop() or not changes or len(changes) % 2:
        raise ValueError("empty or incomplete change list")
    for header in changes[::2]:
        if not header.startswith(
            (":100644 100644 ", ":000000 100644 ", ":100644 000000 ")
        ):
            return None
    return set(changes[1::2])


def check_base(repository: Path, base: str, head: str) -> str:
    for revision in (base, head):
        if (
            not SHA.fullmatch(revision)
            or git(repository, "cat-file", "-t", revision) != b"commit\n"
        ):
            raise ValueError("expected a full commit ID")
    if git(repository, "rev-parse", "--is-shallow-repository") != b"false\n":
        raise ValueError("shallow history")
    remote = git(repository, "rev-parse", "refs/remotes/origin/master")
    if remote != f"{base}\n".encode():
        raise ValueError("master changed")
    bases = git(repository, "merge-base", "--all", base, head).decode().splitlines()
    if len(bases) != 1 or bases[0] == head:
        raise ValueError("expected one base and a distinct PR head")
    common = bases[0]
    if common == base:
        return "current"
    proposed = changed_paths(repository, common, head)
    landed = changed_paths(repository, common, base)
    if proposed is None or landed is None:
        return "update"
    if not all(independent_candidate(path) for path in proposed):
        return "update"
    if not all(permits_review(path) for path in landed):
        return "update"
    if {path.casefold() for path in proposed} & {path.casefold() for path in landed}:
        return "update"
    return "review independence"


def main() -> None:
    if len(sys.argv) != 3:
        sys.exit("Usage: python -m scripts.ci.merge_base MASTER_SHA REVIEWED_HEAD_SHA")
    try:
        decision = check_base(Path.cwd(), sys.argv[1], sys.argv[2])
    except (OSError, ValueError, subprocess.SubprocessError):
        sys.exit("Cannot verify revisions. Resolve the history or update the branch.")
    sys.stdout.write(f"{decision}\n")
    if decision == "review independence":
        sys.exit(2)
    if decision != "current":
        sys.exit(1)


if __name__ == "__main__":
    main()
