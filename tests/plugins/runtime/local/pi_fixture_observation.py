import asyncio
import socket
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from types import TracebackType
from typing import Self


class FixtureObservation:
    def __init__(self, feedback: Path, mode: str, *, read: bool = False) -> None:
        self.feedback = feedback
        self.enabled = mode == "success" or (read and mode == "late_unknown")
        self.complete_remaining_ms: int | None = None
        self.ack_remaining_ms: int | None = None
        self.loop = asyncio.get_running_loop()
        self.receiver: socket.socket | None = None
        self.cutoff: float | None = None
        self.phase: str | None = None

    def __enter__(self) -> Self:
        if self.enabled:
            try:
                self.receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
                self.receiver.setblocking(False)
                self.receiver.bind(str(self.feedback.with_name("fx")))
                self.loop.add_reader(self.receiver.fileno(), self.receive)
                self.phase = "??"
            except (OSError, RuntimeError, ValueError):
                self.stop()
        return self

    def __exit__(
        self,
        error_type: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self.stop()

    def fixture_data(self) -> dict[str, str | bool]:
        data: dict[str, str | bool] = {"feedback": str(self.feedback)}
        if self.receiver is not None:
            data["observe_pi_fixture"] = True
        return data

    def receive(self) -> None:
        if self.receiver is None:
            return
        try:
            mark = self.receiver.recv(2)
            received = self.loop.time()
        except BlockingIOError:
            return
        except (OSError, RuntimeError, ValueError):
            self.stop()
            self.phase = None
            return
        self.record(mark, received)

    def record(self, mark: bytes, received: float) -> None:
        if self.receiver is None:
            return
        if self.cutoff is None:
            self.stop()
            self.phase = None
        elif received >= self.cutoff:
            self.stop()
        elif self.phase == "??" and mark == b"A":
            self.phase = "A?"
        elif self.phase in ("??", "A?") and mark == b"C":
            self.phase = self.phase[0] + "C"
        else:
            self.stop()
            self.phase = None

    def stop(self) -> None:
        receiver, self.receiver = self.receiver, None
        if receiver is None:
            return
        try:
            try:
                if not self.loop.remove_reader(receiver.fileno()):
                    self.phase = None
            finally:
                receiver.close()
        except (OSError, RuntimeError, ValueError):
            self.phase = None

    def annotate(self, note: str, *, limit: int | None = None) -> str:
        self.stop()
        if self.phase is None:
            return note
        extended = f"{note} fx={self.phase}"
        return note if limit is not None and len(extended) > limit else extended

    @asynccontextmanager
    async def read_deadline(
        self,
        timer: asyncio.Timeout,
        process: asyncio.subprocess.Process,
        finished: asyncio.Task[tuple[bytes, bytes]],
    ) -> AsyncGenerator[float]:
        cancelled: asyncio.CancelledError | None = None
        try:
            async with timer:
                deadline = timer.when()
                assert deadline is not None
                self.cutoff = deadline
                try:
                    yield deadline
                except asyncio.CancelledError as cause:
                    cancelled = cause
                    raise
        except TimeoutError as failure:
            if (
                self.enabled
                and timer.expired()
                and cancelled is not None
                and failure.__cause__ is cancelled
            ):
                stdout_eof = None if process.stdout is None else process.stdout.at_eof()
                stderr_eof = None if process.stderr is None else process.stderr.at_eof()
                note = (
                    f"complete_remaining_ms={self.complete_remaining_ms} "
                    f"ack_remaining_ms={self.ack_remaining_ms} "
                    f"returncode={process.returncode} "
                    f"communicate_done={finished.done()} "
                    f"communicate_cancelled={finished.cancelled()} "
                    f"stdout_eof={stdout_eof} stderr_eof={stderr_eof}"
                )
                failure.add_note(self.annotate(note))
            raise
