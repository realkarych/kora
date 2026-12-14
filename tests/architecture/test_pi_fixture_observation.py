import asyncio
import socket
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from kora.plugins.runtime.local.pi_read_stage import PI_TEXT_ATTEMPTS, PiTextAttempt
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
