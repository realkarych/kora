from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Protocol

from kora.protocols.attempt_trace import AttemptTrace


class TraceObserver(Protocol):
    def feed(self, stream: int, data: bytes) -> None: ...

    def finish(self) -> AttemptTrace: ...


Factory = Callable[[str | None, str | None], TraceObserver]
_FAILURES = (ValueError, OverflowError, RecursionError)


class TurnCapture:
    def __init__(self, factory: Factory, *, attached: bool) -> None:
        self.attached = attached
        self._factory = factory
        self._pending: list[bytes] = []
        self._remaining = 2**21
        self._observer: TraceObserver | None = None
        self._active = True
        self._started = False

    def begin(self) -> None:
        self._started = True

    def bind(self, thread: str | None, turn: str | None) -> None:
        if not self._active:
            return
        self.begin()
        try:
            self._observer = self._factory(thread, turn)
            for data in self._pending:
                self._observer.feed(1, data)
        except _FAILURES:
            self._active = False
        finally:
            self._pending.clear()

    def feed(self, data: bytes, *, attached: bool) -> None:
        if not self._active or not self._started or attached != self.attached:
            return
        if self._observer is None:
            self._remaining -= len(data)
            if self._remaining < 0 or len(self._pending) >= 2048:
                self._active = False
                self._pending.clear()
            else:
                self._pending.append(data)
            return
        try:
            self._observer.feed(1, data)
        except _FAILURES:
            self._active = False

    def finish(self) -> AttemptTrace | None:
        if not self._active or self._observer is None:
            return None
        self._active = False
        try:
            trace = self._observer.finish()
            return trace if trace.turns else None
        except _FAILURES:
            return None


_current: ContextVar[TurnCapture | None] = ContextVar("turn_capture", default=None)


@contextmanager
def observing(capture: TurnCapture | None) -> Generator[None]:
    token = _current.set(capture)
    try:
        yield
    finally:
        _current.reset(token)


def observe_stdout(data: bytes, *, attached: bool = False) -> None:
    capture = _current.get()
    if capture is not None:
        capture.feed(data, attached=attached)


def begin_codex() -> None:
    capture = _current.get()
    if capture is not None:
        capture.begin()


def bind_codex(thread: str, turn: str) -> None:
    capture = _current.get()
    if capture is not None:
        capture.bind(thread, turn)
