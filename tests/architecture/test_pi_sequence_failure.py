import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from tests.plugins.runtime.local.pi_sequence_failure import (
    SEQUENCE_MODES,
    SequenceFailureAttempt,
    SequenceFailureRecord,
)

LANE = "local-runtime-launch-5"
DIRECTORY = Path("scaffold-evidence") / f"scaffold-tests-macos-15-3.11.18-{LANE}"
RECORD = DIRECTORY / "sequence-failure.json"
PRIVATE = "private-child-output"


def fail_sequence(error: AssertionError) -> None:
    raise error


def interrupted_sequence() -> None:
    attempt = SequenceFailureAttempt()
    original = AssertionError(PRIVATE)
    original.add_note(PRIVATE)
    with SequenceFailureRecord("success", attempt):
        assert RECORD.exists() == (sys.argv[1] == "existing")
    assert not attempt.started
    assert RECORD.exists() == (sys.argv[1] == "existing")
    temporary = TemporaryDirectory()

    with pytest.raises(AssertionError) as failure:
        with SequenceFailureRecord("success", attempt), temporary:
            fail_sequence(original)

    assert failure.value is original
    assert attempt.started == (sys.argv[1] != "disabled")
    assert not Path(temporary.name).exists()
    if sys.argv[1] in ("unavailable", "restored"):
        assert original.__notes__ == [
            PRIVATE,
            "Could not save the installed Pi sequence failure record",
        ]
    else:
        assert original.__notes__ == [PRIVATE]
    if sys.argv[1] == "restored":
        DIRECTORY.mkdir()
    for mode in SEQUENCE_MODES[1:]:
        later = TimeoutError(PRIVATE)
        with (
            pytest.raises(TimeoutError) as escaped,
            SequenceFailureRecord(mode, attempt),
        ):
            raise later
        assert escaped.value is later
        assert not hasattr(later, "__notes__")
    signal.raise_signal(signal.SIGTERM)


def run_sequence(root: Path, lane: str, outcome: str) -> int:
    return subprocess.run(
        [sys.executable, "-m", "tests.architecture.test_pi_sequence_failure", outcome],
        cwd=root,
        env={
            **os.environ,
            "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
            "KORA_SCAFFOLD_LANE": lane,
            "KORA_SCAFFOLD_DIRECTORY": str(root.resolve() / DIRECTORY),
        },
        capture_output=True,
        check=False,
        timeout=15,
    ).returncode


def test_sequence_keeps_only_the_first_failure_after_interruption(
    tmp_path: Path,
) -> None:
    (tmp_path / DIRECTORY).mkdir(parents=True)

    status = run_sequence(tmp_path, LANE, "record")

    assert status == -signal.SIGTERM
    data = (tmp_path / RECORD).read_bytes()
    assert len(data) <= 256
    assert PRIVATE.encode() not in data
    assert json.loads(data) == {
        "mode": "success",
        "category": "assertion",
        "line": fail_sequence.__code__.co_firstlineno + 1,
    }


def test_sequence_only_retries_recording_in_a_new_run(tmp_path: Path) -> None:
    (tmp_path / DIRECTORY).parent.mkdir()

    assert run_sequence(tmp_path, LANE, "restored") == -signal.SIGTERM
    assert not (tmp_path / RECORD).exists()

    assert run_sequence(tmp_path, LANE, "record") == -signal.SIGTERM
    assert json.loads((tmp_path / RECORD).read_bytes())["mode"] == "success"


def test_sequence_keeps_an_existing_record_in_a_new_run(tmp_path: Path) -> None:
    (tmp_path / DIRECTORY).mkdir(parents=True)
    (tmp_path / RECORD).write_bytes(b"first")

    assert run_sequence(tmp_path, LANE, "existing") == -signal.SIGTERM
    assert (tmp_path / RECORD).read_bytes() == b"first"


@pytest.mark.parametrize("destination", ["missing", "symlink", "other_lane"])
def test_sequence_preserves_failure_without_writing_elsewhere(
    tmp_path: Path, destination: str
) -> None:
    directory = tmp_path / DIRECTORY
    target = tmp_path / "target"
    target.mkdir()
    directory.parent.mkdir()
    if destination == "symlink":
        directory.symlink_to(target, target_is_directory=True)
    elif destination == "other_lane":
        directory.mkdir()

    status = (
        run_sequence(tmp_path, "local-runtime-launch-1", "disabled")
        if destination == "other_lane"
        else run_sequence(tmp_path, LANE, "unavailable")
    )

    assert status == -signal.SIGTERM
    assert not (tmp_path / RECORD).exists()
    assert not tuple(target.iterdir())


if __name__ == "__main__":
    interrupted_sequence()
