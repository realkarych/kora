import os
import re
import shutil
import subprocess
from pathlib import Path

INSTRUCTION_PATHS = frozenset({"AGENTS.md", ".claude/skills/kora-verify/SKILL.md"})
TEST_INPUTS = frozenset(
    {
        "docs/decisions/0026-package-layers.md",
        "knowledge/architecture/current.md",
        "knowledge/architecture/detailed.md",
        "knowledge/specs/ir.md",
        "knowledge/specs/protocols.md",
    }
)
SCHEMA_TREES = ("knowledge/specs/artifacts/", "knowledge/specs/examples/")
DOCUMENT = re.compile(
    r"(?:docs|knowledge)/(?:[A-Za-z0-9][A-Za-z0-9_-]*/)*[A-Za-z0-9][A-Za-z0-9_.-]*\.md"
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


def document_edit(repository: Path, header: str, path: str) -> bool:
    change = TEXT_EDIT.fullmatch(header)
    if change is None or change[1] == change[2]:
        return False
    if path not in INSTRUCTION_PATHS and path != "README.md":
        if not DOCUMENT.fullmatch(path):
            return False
        if path in TEST_INPUTS or path.startswith(SCHEMA_TREES):
            return False
    before = document_text(repository, change[1])
    after = document_text(repository, change[2])
    if path == "README.md":
        return fingerprint(before) == fingerprint(after)
    return all("ir.schema.json#/$defs/" not in text for text in (before, after))


def editorial(repository: Path, base: str, head: str) -> bool:
    for revision in (base, head):
        if SHA.fullmatch(revision) is None:
            return False
        if git(repository, "cat-file", "-t", revision) != b"commit\n":
            return False
    if git(repository, "rev-parse", "--is-shallow-repository") != b"false\n":
        return False
    if git(repository, "merge-base", "--all", base, head) != f"{base}\n".encode():
        return False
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
        return False
    return all(
        document_edit(repository, changes[index], changes[index + 1])
        for index in range(0, len(changes), 2)
    )


def main() -> None:
    full = True
    try:
        full = os.environ.get("KORA_EVENT_NAME") != "pull_request" or not editorial(
            Path.cwd(),
            os.environ.get("KORA_BASE_REVISION", ""),
            os.environ.get("KORA_HEAD_REVISION", ""),
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        full = True
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        output.write(f"full={str(full).lower()}\n")


if __name__ == "__main__":
    main()
