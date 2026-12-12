import asyncio
import json
import os
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType

import pytest

from scripts.ci.lane_plan import MACOS_PI_SEQUENCE_LANE

SEQUENCE_MODES = (
    "success",
    "unknown",
    "stop",
    "scoped_stop",
    "publication_stop",
    "repeat",
    "ordinary",
)
LANE_DIRECTORY = f"scaffold-tests-macos-15-3.11.17-{MACOS_PI_SEQUENCE_LANE}"


def failure_category(error: BaseException) -> str:
    if isinstance(error, AssertionError):
        return "assertion"
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, pytest.fail.Exception):
        return "pytest_failure"
    if isinstance(error, asyncio.CancelledError):
        return "cancelled"
    if isinstance(error, OSError):
        return "os_error"
    if isinstance(error, ValueError):
        return "value_error"
    return "other"


def record_first_failure(data: bytes) -> None:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        root = os.open("scaffold-evidence", flags)
        stack.callback(os.close, root)
        lane = os.open(LANE_DIRECTORY, flags, dir_fd=root)
        stack.callback(os.close, lane)
        descriptor = os.open(
            "sequence-failure.json",
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=lane,
        )
        stack.callback(os.close, descriptor)
        if os.write(descriptor, data) != len(data):
            raise OSError("incomplete sequence failure record")


@dataclass(slots=True)
class SequenceFailureAttempt:
    started: bool = False


@dataclass(frozen=True)
class SequenceFailureRecord:
    mode: str
    attempt: SequenceFailureAttempt

    def __enter__(self) -> None:
        pass

    def __exit__(
        self,
        error_type: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        if (
            error is None
            or trace is None
            or self.attempt.started
            or self.mode not in SEQUENCE_MODES
            or os.environ.get("KORA_SCAFFOLD_LANE") != MACOS_PI_SEQUENCE_LANE
        ):
            return
        self.attempt.started = True
        source = trace.tb_frame.f_code.co_filename
        line = trace.tb_lineno
        while trace.tb_next is not None:
            trace = trace.tb_next
            if trace.tb_frame.f_code.co_filename == source:
                line = trace.tb_lineno
        fields = {"mode": self.mode, "category": failure_category(error), "line": line}
        try:
            directory = Path.cwd() / "scaffold-evidence" / LANE_DIRECTORY
            if os.environ.get("KORA_SCAFFOLD_DIRECTORY") != str(directory):
                raise OSError("unexpected sequence evidence directory")
            record_first_failure(json.dumps(fields).encode("ascii") + b"\n")
        except FileExistsError:
            return
        except OSError:
            error.add_note("Could not save the installed Pi sequence failure record")
