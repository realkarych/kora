import os
import re
import shutil
import subprocess
from pathlib import Path

COMMAND_FILES = frozenset(
    {
        "src/kora/cli/open_console.py",
        "src/kora/cli/parameters.py",
        "tests/cli/test_open_console.py",
        "tests/cli/test_trigger_command.py",
        "tests/cli/test_trigger_parameters.py",
    }
)
CONSOLE_FILE = re.compile(
    r"web/(?:src/[A-Za-z0-9_-]+\.(?:ts|tsx|css)|tests/browser/[A-Za-z0-9_-]+\.ts)"
)
TEST_INPUTS = frozenset(
    {
        "design/architecture.md",
        "design/README.md",
        "design/graph.md",
        "design/trust.md",
    }
)
DOCUMENT = re.compile(
    r"design/(?:[A-Za-z0-9][A-Za-z0-9_-]*/)*[A-Za-z0-9][A-Za-z0-9_.-]*\.md"
)
MAX_DOCUMENT_BYTES = 1024 * 1024
SHA = re.compile(r"[0-9a-f]{40}")
TEXT_EDIT = re.compile(r":100644 100644 ([0-9a-f]{40}) ([0-9a-f]{40}) M")
MARKUP = re.compile(r"[`\[\]<>#*_~\\|{}!]|^(?:\s|[-+>] |[0-9]+[.)] )")


def git(repository: Path, *arguments: str) -> bytes:
    executable = shutil.which("git")
    if executable is None:
        raise FileNotFoundError("git is required")
    return subprocess.run(
        [executable, "--no-replace-objects", "-C", str(repository), *arguments],
        check=True,
        capture_output=True,
        timeout=30,
    ).stdout


def document_text(repository: Path, oid: str) -> str:
    size = int(git(repository, "cat-file", "-s", oid))
    if size > MAX_DOCUMENT_BYTES:
        raise ValueError("document is too large")
    content = git(repository, "cat-file", "blob", oid)
    if len(content) != size or b"\0" in content:
        raise ValueError("invalid document content")
    return content.decode("utf-8")


def fingerprint(text: str) -> tuple[str, ...]:
    normalized = text.replace("\r\n", "\n")
    if (
        any(marker in text for marker in ("```", "~~~", "<", ">"))
        or "\r" in normalized
        or any(character.isspace() and character not in " \n\r" for character in text)
    ):
        return (text,)
    text = normalized.rstrip("\n")
    paragraphs = text.split("\n\n")
    return tuple(
        " ".join(paragraph.split())
        if paragraph
        and all(
            not MARKUP.search(line)
            and re.fullmatch(r"[=-]+\s*", line) is None
            and not line.endswith("  ")
            for line in paragraph.split("\n")
        )
        else paragraph
        for paragraph in paragraphs
    )


def component(repository: Path, header: str, path: str) -> str:
    change = TEXT_EDIT.fullmatch(header)
    if change is None or change[1] == change[2]:
        return "full"
    if path in COMMAND_FILES:
        return "commands"
    if CONSOLE_FILE.fullmatch(path):
        return "console"
    if path not in {"AGENTS.md", "README.md"} and (
        not DOCUMENT.fullmatch(path) or path in TEST_INPUTS
    ):
        return "full"
    before = document_text(repository, change[1])
    after = document_text(repository, change[2])
    if path == "README.md":
        return "docs" if fingerprint(before) == fingerprint(after) else "full"
    return (
        "docs"
        if all("ir.schema.json#/$defs/" not in text for text in (before, after))
        else "full"
    )


def verification_scope(repository: Path, base: str, head: str) -> str:
    for revision in (base, head):
        if SHA.fullmatch(revision) is None:
            return "full"
        if git(repository, "cat-file", "-t", revision) != b"commit\n":
            return "full"
    if git(repository, "rev-parse", "--is-shallow-repository") != b"false\n":
        return "full"
    if git(repository, "merge-base", "--all", base, head) != f"{base}\n".encode():
        return "full"
    delta = git(
        repository,
        "diff",
        "--raw",
        "--no-abbrev",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        "--ignore-submodules=none",
        "-z",
        base,
        head,
        "--",
    )
    changes = delta.decode().split("\0")
    if changes.pop() or not changes or len(changes) % 2:
        return "full"
    selected = {
        component(repository, changes[index], changes[index + 1])
        for index in range(0, len(changes), 2)
    }
    return selected.pop() if len(selected) == 1 else "full"


def main() -> None:
    scope = "full"
    if os.environ.get("KORA_EVENT_NAME") == "pull_request":
        try:
            scope = verification_scope(
                Path.cwd(),
                os.environ.get("KORA_BASE_REVISION", ""),
                os.environ.get("KORA_HEAD_REVISION", ""),
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            scope = "full"
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        output.write(f"full={str(scope == 'full').lower()}\n")
        if scope != "full":
            output.write(f"component={scope}\n")


if __name__ == "__main__":
    main()
