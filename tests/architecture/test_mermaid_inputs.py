import os
import select
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci.mermaid_inputs import BLOCK_SIZE, has_fence

ROOT = Path(__file__).resolve().parents[2]
SELECTOR = "scripts/ci/mermaid_inputs.py"
COMMAND = (sys.executable, "-I", "-B", str(ROOT / SELECTOR))
FENCE = b"```mermaid"
BOM = b"\xef\xbb\xbf"


def command(name: str) -> str:
    path = shutil.which(name)
    assert path is not None
    return path


def invoke(
    directory: Path,
    *args: str,
    data: bytes = b"",
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        args, cwd=directory, input=data, capture_output=True, timeout=10, check=False
    )


def test_git_list_preserves_literal_entries_and_research(tmp_path: Path) -> None:
    git = command("git")
    invoke(tmp_path, git, "init", "-q").check_returncode()
    tracked = ["edited.md", "tracked.md"]
    others = [
        "-leading.md",
        "line\nbreak.md",
        "two words.md",
        "literal*[1]?.md",
        "back\\slash.md",
        "数据.md",
        ".hidden/guide.md",
        "knowledge/research/report.md",
    ]
    for path in tracked:
        (tmp_path / path).write_bytes(b"before")
    invoke(tmp_path, git, "add", "--", *tracked).check_returncode()
    (tmp_path / ".gitignore").write_text("ignored.md\ntracked.md\n")
    (tmp_path / "plain.md").write_bytes(b" ```mermaid\n:::mermaid")
    for path in [*tracked, *others, "ignored.md", "other.txt"]:
        document = tmp_path / path
        document.parent.mkdir(parents=True, exist_ok=True)
        document.write_bytes(BOM + FENCE + b"\r\n" + FENCE)
    listing = invoke(
        tmp_path,
        git,
        "ls-files",
        "--cached",
        "--others",
        "--exclude-standard",
        "-z",
        "--",
        "*.md",
    )
    listing.check_returncode()
    records = listing.stdout.split(b"\0")[:-1]
    expected = {p.encode() for p in tracked + others}
    data = listing.stdout + b"tracked.md\0"

    paths = invoke(tmp_path, *COMMAND, "--paths", data=data)
    selected = invoke(
        tmp_path, command("xargs"), "-0", *COMMAND, "--", data=paths.stdout
    )
    count = invoke(tmp_path, *COMMAND, "--count", data=selected.stdout)

    paths.check_returncode()
    selected.check_returncode()
    count.check_returncode()
    assert set(records) == expected | {b"plain.md"}
    assert len(records) == len(expected) + 1
    assert paths.stdout == data
    assert selected.stdout == data.replace(b"plain.md\0", b"")
    assert count.stdout == f"{len(expected) + 1}\n".encode()


def test_nonmatching_middle_batch_fails_the_whole_selection(tmp_path: Path) -> None:
    (tmp_path / "match.md").write_bytes(FENCE)
    (tmp_path / "plain.md").write_bytes(b"plain")
    data = b"match.md\0plain.md\0match.md\0"

    result = invoke(
        tmp_path, command("xargs"), "-0", "-n", "1", *COMMAND, "--", data=data
    )

    assert result.returncode != 0
    assert b"no match in a batch" in result.stderr
    assert result.stdout.startswith(b"match.md\0")


def test_prefix_splits_and_line_boundaries() -> None:
    text = BOM + FENCE + "图".encode() + b"\r\n"
    later = "α".encode() + b"\r\n" + FENCE

    matches = [
        has_fence((data[:index], data[index:]))
        for data in (text, later)
        for index in range(len(data) + 1)
    ]

    assert all(matches)
    assert not has_fence([b"line\r" + FENCE, b"\n " + FENCE])
    assert not has_fence([BOM, BOM + FENCE, b"\n```Mermaid"])
    assert not has_fence([b"\n:::mermaid\n"])
    assert not has_fence([b"a" * BLOCK_SIZE, FENCE])


def test_long_line_and_partial_prefix_at_block_boundary(tmp_path: Path) -> None:
    target = tmp_path / "long.md"
    target.write_bytes(b"x" * (3 * BLOCK_SIZE - 4) + b"\n" + FENCE)

    result = invoke(tmp_path, *COMMAND, "--", target.name)

    result.check_returncode()
    assert result.stdout == b"long.md\0"


def test_deep_repeated_entries_close_files_and_ancestors(tmp_path: Path) -> None:
    name = "d/" * 48 + "diagram.md"
    target = tmp_path / name
    target.parent.mkdir(parents=True)
    target.write_bytes(FENCE)

    result = invoke(
        tmp_path,
        command("bash"),
        "-c",
        'ulimit -n 32 && exec "$@"',
        "bounded-discovery",
        *COMMAND,
        "--",
        *([name] * 40),
    )

    result.check_returncode()
    assert result.stdout == (name.encode() + b"\0") * 40


def test_missing_tracked_input_still_fails_after_a_match(tmp_path: Path) -> None:
    git = command("git")
    invoke(tmp_path, git, "init", "-q").check_returncode()
    first = tmp_path / "first.md"
    second = tmp_path / "second.md"
    first.write_bytes(FENCE)
    second.write_bytes(FENCE)
    invoke(tmp_path, git, "add", "--", first.name, second.name).check_returncode()
    second.unlink()

    listed = invoke(tmp_path, git, "ls-files", "-z", "--", "*.md")
    result = invoke(
        tmp_path, command("xargs"), "-0", *COMMAND, "--", data=listed.stdout
    )

    assert listed.stdout == b"first.md\0second.md\0"
    assert result.stdout == b"first.md\0"
    assert result.returncode != 0
    assert b"FileNotFoundError" in result.stderr


@pytest.mark.parametrize("tail", [b"\x00", b"\xff", b"\xef\xbb", b"\xe2\x82"])
def test_invalid_tail_after_a_match_refuses_the_file(
    tmp_path: Path, tail: bytes
) -> None:
    path = tmp_path / "sensitive.md"
    path.write_bytes(FENCE + b"x" * BLOCK_SIZE + tail)

    result = invoke(tmp_path, *COMMAND, "--", path.name)

    assert result.returncode == 2
    assert not result.stdout
    assert b"sensitive" not in result.stderr


@pytest.mark.parametrize("mode", ["--paths", "--count"])
def test_list_framing_across_blocks(tmp_path: Path, mode: str) -> None:
    first = b"a" * (BLOCK_SIZE - 1) + b"\0"
    valid = first + b"tail.md\0"
    invalid = [b"", b"\0", first + b"\0", valid[:-1], b"\xff\0"]

    result = invoke(tmp_path, *COMMAND, mode, data=valid)
    failures = [invoke(tmp_path, *COMMAND, mode, data=data) for data in invalid]

    result.check_returncode()
    assert result.stdout == (valid if mode == "--paths" else b"2\n")
    assert all(failure.returncode == 2 for failure in failures)


def test_refuse_missing_nonregular_and_unsafe_paths(tmp_path: Path) -> None:
    private = tmp_path / "private"
    private.mkdir()
    (private / "target.md").write_bytes(FENCE)
    (tmp_path / "link.md").symlink_to(private / "target.md")
    (tmp_path / "alias").symlink_to(private)
    os.mkfifo(tmp_path / "pipe.md")
    (tmp_path / "utf16.md").write_bytes("```mermaid".encode("utf-16"))
    bad = [
        "missing.md",
        "private",
        "link.md",
        "alias/target.md",
        "private/../private/target.md",
        str(private / "target.md"),
        "pipe.md",
        "utf16.md",
        os.fsdecode(b"\xff.md"),
    ]

    results = [invoke(tmp_path, *COMMAND, "--", name) for name in bad]

    assert all(result.returncode == 2 and not result.stdout for result in results)
    assert all(b"private" not in result.stderr for result in results)


def test_real_read_and_output_errors_fail(tmp_path: Path) -> None:
    path = tmp_path / "found.md"
    path.write_bytes(FENCE)
    with (tmp_path / "sink").open("wb") as sink, path.open("rb") as source:
        read = subprocess.run(
            [*COMMAND, "--paths"],
            stdin=sink,
            capture_output=True,
            timeout=10,
            check=False,
        )
        write = subprocess.run(
            [*COMMAND, "--", path.name],
            cwd=tmp_path,
            stdout=source,
            stderr=subprocess.PIPE,
            timeout=10,
            check=False,
        )

    assert read.returncode == 2
    assert write.returncode == 2
    assert b"OSError" in read.stderr
    assert b"OSError" in write.stderr


def test_streaming_list_releases_pipes_on_termination() -> None:
    record = b"live.md\0"
    with subprocess.Popen(
        [*COMMAND, "--paths"], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as process:
        try:
            assert process.stdin is not None
            assert process.stdout is not None
            process.stdin.write(record)
            process.stdin.flush()
            assert select.select([process.stdout], [], [], 10)[0]
            echoed = process.stdout.read(len(record))

            process.terminate()
            status = process.wait(timeout=10)

            assert echoed == record
            assert status == -signal.SIGTERM
            assert process.stdout.read() == b""
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)
