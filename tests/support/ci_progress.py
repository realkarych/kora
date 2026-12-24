from __future__ import annotations

import hashlib
import os
import re
import stat
import sys
import time
from collections import deque
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Literal, TextIO, get_args

Phase = Literal[
    "startup",
    "test",
    "cleanup",
    "sqlite-copy",
    "postgres-create",
    "postgres-drop",
    "database-ready",
    "database-close",
    "await-progress",
    "claim",
    "execute",
    "evaluation-step",
    "read-snapshot",
    "report",
    "worker-turn",
    "worker-stop",
    "finished",
]


class Progress:
    def __init__(self) -> None:
        self.stream: TextIO | None = None
        self.started = 0
        self.test = "0" * 16
        self.test_start = ""
        self.recent: deque[str] = deque(maxlen=6)

    @contextmanager
    def track(self, path: Path) -> Generator[None, None, None]:
        with path.open("x", encoding="ascii") as stream:
            self.stream = stream
            self.started = time.monotonic_ns()
            self.test = "0" * 16
            self.test_start = ""
            self.recent.clear()
            try:
                self.mark("startup")
                yield
                self.mark("finished")
            finally:
                self.stream = None

    def mark(self, phase: Phase, node: str | None = None) -> None:
        if self.stream is None:
            return
        if node is not None:
            self.test = hashlib.sha256(node.encode()).hexdigest()[:16]
        elapsed = (time.monotonic_ns() - self.started) // 1_000_000
        entry = f"{elapsed}ms {self.test} {phase}\n"
        if phase == "test":
            self.test_start = entry
        self.recent.append(entry)
        if self.test_start and self.test_start not in self.recent:
            self.recent[0] = self.test_start
        self.stream.seek(0)
        self.stream.write("".join(self.recent))
        self.stream.truncate()
        self.stream.flush()


progress = Progress()


def read_regular(path: Path, limit: int) -> bytes:
    if path.is_symlink() or not path.is_file():
        return b""
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return b""
        return stream.read(limit)


def last_phases(path: Path) -> list[str]:
    data = read_regular(path, 513)
    lines = data.splitlines()
    if len(data) > 512 or len(lines) > 6:
        return []
    result: list[str] = []
    for line in lines:
        if re.fullmatch(rb"[0-9]{1,10}ms [a-f0-9]{16} [a-z-]{1,24}", line):
            text = line.decode("ascii")
            if text.split()[-1] in get_args(Phase):
                result.append(text)
    return result


def exit_problem(path: Path) -> str | None:
    data = read_regular(path, 5)
    if not data:
        return "no exit status recorded"
    if data == b"0\n":
        return None
    if data == b"1\n":
        return "pytest failure"
    if data in (b"2\n", b"130\n", b"143\n"):
        return "interrupted"
    return "unsuccessful process"


def job_context(environment: Mapping[str, str]) -> str:
    fields = (
        ("KORA_SCAFFOLD_RUN", r"[1-9][0-9]{0,18}"),
        ("KORA_SCAFFOLD_ATTEMPT", r"[1-9][0-9]{0,8}"),
        ("KORA_WORKFLOW_REVISION", r"[0-9a-f]{40}"),
        ("KORA_SCAFFOLD_OS", r"ubuntu-24\.04|macos-15"),
        ("KORA_SCAFFOLD_PYTHON", r"3\.[0-9]{2}\.[0-9]{1,2}"),
        ("KORA_SCAFFOLD_LANE", r"general-[1-9][0-9]?"),
    )
    values: list[str] = []
    for name, pattern in fields:
        value = environment.get(name, "")
        if not re.fullmatch(pattern, value):
            return ""
        values.append(value)
    run, attempt, revision, system, python, lane = values
    return (
        f"Run {run}, attempt {attempt}, `{revision}`, "
        f"{system}, Python {python}, {lane}\n\n"
    )


def failure_summary(directory: Path) -> str:
    lines: list[str] = []
    for number in (1, 2, 3):
        child = f"child-{number}"
        problem = exit_problem(directory / f"{child}.exit")
        xml = directory / f"{child}.xml"
        present = not xml.is_symlink() and xml.is_file() and xml.stat().st_size > 0
        if problem is None and present:
            continue
        report = "report file present" if present else "missing test report"
        lines.append(f"- {child} — {problem or 'exit status 0'}, {report}")
        for phase in last_phases(directory / f"{child}.progress"):
            lines.append(f"  - `{phase}`")
    if not lines:
        return ""
    return (
        "### Incomplete general tests\n\n"
        + job_context(os.environ)
        + "Last observed phases since process start\n\n"
        + "\n".join(lines)
        + "\n"
    )


if __name__ == "__main__":
    summary = failure_summary(Path(sys.argv[1]))
    if summary:
        sys.stdout.write(summary)
        if path := os.environ.get("GITHUB_STEP_SUMMARY"):
            with Path(path).open("a", encoding="utf-8") as output:
                output.write(summary)
