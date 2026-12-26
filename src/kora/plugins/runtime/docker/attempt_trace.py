from typing import Literal

from kora.plugins.harness.attempt_trace import HarnessTrace
from kora.plugins.harness.codex.personal import FRAME_BYTES
from kora.protocols.attempt_trace import AttemptTrace, TraceWriter


class AttachedTrace:
    """Feed demultiplexed attach_stdio frames after binding the native session."""

    def __init__(
        self,
        harness: Literal["codex", "pi"],
        *,
        writer: TraceWriter | None = None,
        thread_id: str | None = None,
        turn_id: str | None = None,
    ) -> None:
        self._trace = HarnessTrace(
            harness, writer=writer, thread_id=thread_id, turn_id=turn_id, team=True
        )
        self._pending = bytearray()
        self._frames = 0
        self._remaining = 16 * 1024 * 1024
        self._closed = False

    def feed(self, stream: int, data: bytes) -> None:
        if self._closed:
            return
        self._frames += 1
        if self._frames > 65_536 or stream not in (1, 2):
            self._stop()
            return
        if stream == 2:
            return
        self._remaining -= len(data)
        if self._remaining < 0:
            self._stop()
            return
        start = 0
        while start < len(data):
            end = data.find(b"\n", start)
            stop = end + 1 if end >= 0 else len(data)
            if stop - start > FRAME_BYTES - len(self._pending):
                self._stop()
                return
            self._pending.extend(data[start:stop])
            if end >= 0:
                self._trace.line(bytes(self._pending))
                self._pending.clear()
            start = stop

    def _stop(self) -> None:
        self._trace.writer.gap()
        self._pending.clear()
        self._closed = True

    def finish(self) -> AttemptTrace:
        if self._pending:
            self._stop()
        self._closed = True
        return self._trace.finish()
