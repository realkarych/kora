import asyncio
import socket
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from kora.plugins.runtime.local.pi_read_stage import PI_TEXT_ATTEMPTS, PiTextAttempt
from tests.architecture.test_pi_sequence_deadline import pending_command
from tests.conformance.lifetime_helpers import turn
from tests.fixtures.provider_tooling.src.kora_tooling_fixture import (
    fixtures_pi_lifetime,
)
from tests.plugins.runtime.local.pi_fixture_observation import FixtureObservation


@pytest.fixture
def feedback() -> Iterator[Path]:
    with TemporaryDirectory(dir="/tmp") as directory:
        yield Path(directory) / "feedback"


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt", [None, PI_TEXT_ATTEMPTS[1]])
async def test_fixture_reports_only_read_or_second_sequence_occurrence(
    feedback: Path, attempt: PiTextAttempt | None
) -> None:
    loop = asyncio.get_running_loop()
    with FixtureObservation(feedback, "success") as observer:
        receiver = observer.receiver
        assert receiver is not None
        descriptor = receiver.fileno()
        assert observer.fixture_data() == {
            "feedback": str(feedback),
            "observe_pi_fixture": True,
        }

        async with asyncio.timeout(5) as timer:
            observer.cutoff = timer.when()
            mark = fixtures_pi_lifetime.mark_fixture
            mark(False, str(feedback), attempt, b"A")
            mark(True, str(feedback), PI_TEXT_ATTEMPTS[0], b"C")
            mark(True, str(feedback), attempt, b"A")
            mark(True, str(feedback), attempt, b"C")
            while observer.phase != "AC":
                await turn()
            note = observer.annotate("original")

        assert note == "original fx=AC"
        assert receiver.fileno() == -1
        assert not loop.remove_reader(descriptor)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("messages", "suffix"),
    [
        ((), " fx=??"),
        ((b"A",), " fx=A?"),
        ((b"C",), " fx=?C"),
        ((b"A", b"A"), ""),
        ((b"C", b"A"), ""),
        ((b"A", b"C", b"C"), ""),
        ((b"A", b"private"), ""),
        ((b"AC",), ""),
        ((b"",), ""),
    ],
)
async def test_fixture_keeps_loss_unknown_and_refuses_ambiguous_marks(
    feedback: Path, messages: tuple[bytes, ...], suffix: str
) -> None:
    with FixtureObservation(feedback, "success") as observer:
        observer.cutoff = asyncio.get_running_loop().time() + 5

        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
            sender.setblocking(False)
            for message in messages:
                sender.sendto(message, str(feedback.with_name("fx")))
                observer.receive()

        assert observer.annotate("original") == "original" + suffix


@pytest.mark.asyncio
@pytest.mark.parametrize("received", [5.0, 6.0])
async def test_fixture_freezes_before_the_cutoff_and_preserves_a_full_note(
    feedback: Path, received: float
) -> None:
    with FixtureObservation(feedback, "success") as observer:
        observer.cutoff = 5.0
        observer.record(b"A", 4.0)

        observer.record(b"C", received)
        observer.record(b"C", 4.5)

        assert observer.annotate("x" * 90, limit=96) == "x" * 90 + " fx=A?"
        assert observer.annotate("x" * 91, limit=96) == "x" * 91


@pytest.mark.asyncio
async def test_fixture_does_not_replace_an_existing_path_or_the_error(
    feedback: Path,
) -> None:
    target = feedback.with_name("fx")
    target.write_bytes(b"occupied")
    original = TimeoutError()

    fixtures_pi_lifetime.mark_fixture(True, str(feedback), None, b"A")
    with (
        pytest.raises(TimeoutError) as escaped,
        FixtureObservation(feedback, "success") as observer,
    ):
        raise original

    assert escaped.value is original
    assert observer.fixture_data() == {"feedback": str(feedback)}
    assert observer.annotate("original") == "original"
    assert target.read_bytes() == b"occupied"


@pytest.mark.asyncio
async def test_fixture_skips_other_modes_and_closes_on_cancellation(
    feedback: Path,
) -> None:
    with FixtureObservation(feedback, "repeat") as disabled:
        assert disabled.fixture_data() == {"feedback": str(feedback)}
        assert not feedback.with_name("fx").exists()
    ready = asyncio.Event()

    async def observe() -> None:
        with FixtureObservation(feedback, "success") as observer:
            assert observer.receiver is not None
            receivers.append(observer.receiver)
            ready.set()
            await asyncio.Event().wait()

    receivers: list[socket.socket] = []
    async with asyncio.TaskGroup() as group, asyncio.timeout(5):
        task = group.create_task(observe())
        await ready.wait()
        (receiver,) = receivers
        descriptor = receiver.fileno()
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as escaped:
            await task

    assert not hasattr(escaped.value, "__notes__")
    assert receiver.fileno() == -1
    assert not asyncio.get_running_loop().remove_reader(descriptor)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "marks", "suffix"),
    [
        ("success", b"AC", " fx=AC"),
        ("late_unknown", b"AC", " fx=AC"),
        ("late_unknown", b"A", " fx=A?"),
        ("late_unknown", b"C", " fx=?C"),
        ("late_unknown", b"", " fx=??"),
        ("late_unknown", b"CA", ""),
    ],
)
async def test_read_expiry_reports_only_timely_marks_before_cleaning_up(
    feedback: Path, mode: str, marks: bytes, suffix: str
) -> None:
    cancellations: list[asyncio.CancelledError] = []
    async with pending_command() as (process, finished):
        with FixtureObservation(feedback, mode, read=True) as observer:
            assert observer.fixture_data()["observe_pi_fixture"] is True
            receiver = observer.receiver
            assert receiver is not None
            descriptor = receiver.fileno()
            timer = asyncio.timeout(10)

            async def expire_read() -> None:
                async with observer.read_deadline(timer, process, finished) as deadline:
                    assert observer.cutoff == deadline
                    observer.complete_remaining_ms = 42
                    observer.ack_remaining_ms = -1
                    for mark in marks:
                        fixtures_pi_lifetime.mark_fixture(
                            True,
                            str(feedback),
                            None,
                            b"A" if mark == ord("A") else b"C",
                        )
                        observer.receive()
                    timer.reschedule(asyncio.get_running_loop().time())
                    try:
                        await asyncio.shield(finished)
                    except asyncio.CancelledError as cancelled:
                        cancellations.append(cancelled)
                        raise

            with pytest.raises(TimeoutError) as escaped:
                await expire_read()

            assert receiver.fileno() == -1
            assert not asyncio.get_running_loop().remove_reader(descriptor)
            assert not finished.done()
            assert process.returncode is None

    (note,) = escaped.value.__notes__
    assert cancellations == [escaped.value.__cause__]
    assert note == (
        "complete_remaining_ms=42 ack_remaining_ms=-1 returncode=None "
        "communicate_done=False communicate_cancelled=False "
        "stdout_eof=False stderr_eof=False" + suffix
    )
    assert len(suffix.encode("ascii")) <= 6


@pytest.mark.asyncio
async def test_late_read_observer_failure_retains_exit_and_stream_state(
    feedback: Path,
) -> None:
    occupied = feedback.with_name("fx")
    occupied.write_bytes(b"occupied")
    async with pending_command() as (process, finished):
        with FixtureObservation(feedback, "late_unknown", read=True) as observer:
            assert observer.fixture_data() == {"feedback": str(feedback)}
            process.terminate()
            await asyncio.wait_for(asyncio.shield(finished), 10)

            with pytest.raises(TimeoutError) as escaped:
                async with observer.read_deadline(
                    asyncio.timeout(0), process, finished
                ):
                    await asyncio.Event().wait()

    assert occupied.read_bytes() == b"occupied"
    assert escaped.value.__notes__ == [
        "complete_remaining_ms=None ack_remaining_ms=None "
        f"returncode={process.returncode} communicate_done=True "
        "communicate_cancelled=False stdout_eof=True stderr_eof=True"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["nested", "replacement", "other_mode"])
async def test_read_never_labels_another_timeout(feedback: Path, case: str) -> None:
    mode = "exit" if case == "other_mode" else "late_unknown"
    other = TimeoutError("inner")
    async with pending_command() as (process, finished):
        with FixtureObservation(feedback, mode, read=True) as observer:
            timer = asyncio.timeout(0 if case != "nested" else 10)

            async def wait_for_result() -> None:
                async with observer.read_deadline(timer, process, finished):
                    if case == "nested":
                        raise other
                    try:
                        await asyncio.shield(finished)
                    except asyncio.CancelledError as cancelled:
                        if case == "replacement":
                            raise other from cancelled
                        raise

            with pytest.raises(TimeoutError) as escaped:
                await wait_for_result()

    assert timer.expired() is (case != "nested")
    assert (escaped.value is other) is (case != "other_mode")
    assert not hasattr(escaped.value, "__notes__")


@pytest.mark.asyncio
async def test_read_external_cancellation_releases_the_observer(
    feedback: Path,
) -> None:
    receivers: list[socket.socket] = []
    async with pending_command() as (process, finished):
        ready = asyncio.Event()

        async def observe() -> None:
            with FixtureObservation(feedback, "late_unknown", read=True) as observer:
                async with observer.read_deadline(
                    asyncio.timeout(10), process, finished
                ):
                    assert observer.receiver is not None
                    receivers.append(observer.receiver)
                    ready.set()
                    await asyncio.shield(finished)

        async with asyncio.TaskGroup() as group, asyncio.timeout(10):
            task = group.create_task(observe())
            await ready.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError) as escaped:
                await task

        assert not hasattr(escaped.value, "__notes__")
        assert not finished.done()
        (receiver,) = receivers
        assert receiver.fileno() == -1


@pytest.mark.asyncio
async def test_read_opt_in_is_local_and_keeps_normal_completion(feedback: Path) -> None:
    with (
        FixtureObservation(feedback, "late_unknown") as sequence,
        FixtureObservation(feedback, "exit", read=True) as other,
    ):
        assert (
            sequence.fixture_data()
            == other.fixture_data()
            == {"feedback": str(feedback)}
        )
    async with pending_command() as (process, finished):
        with FixtureObservation(feedback, "late_unknown", read=True) as observer:
            receiver = observer.receiver
            assert receiver is not None

            async with observer.read_deadline(asyncio.timeout(10), process, finished):
                process.terminate()
                await asyncio.shield(finished)

        assert finished.done()
        assert receiver.fileno() == -1
