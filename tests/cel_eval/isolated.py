from collections.abc import Callable, Generator, Iterator
from contextlib import ExitStack, contextmanager
from threading import Event

import pytest

from kora.cel_eval.binding import load_binding
from kora.cel_eval.thread import EvaluationThread, Settings


class _Retired(Exception):
    pass


class _IsolatedThread(EvaluationThread):
    def __init__(self, settings: Settings | None) -> None:
        self.retiring = Event()
        self.retired_cleanly = False
        super().__init__(load_binding(), settings)

    def _reap_loops(self) -> None:
        super()._reap_loops()
        if self.retiring.is_set() and not self.snapshot().diagnostics:
            raise _Retired

    def _advance(self) -> bool:
        try:
            return super()._advance()
        except _Retired:
            self.retired_cleanly = not self.snapshot().failed
            return False


@contextmanager
def isolated_owner(settings: Settings | None = None) -> Generator[EvaluationThread]:
    owner = _IsolatedThread(settings)
    try:
        yield owner
    finally:
        with owner.condition:
            before = owner.snapshot()
            owner.retiring.set()
            owner.condition.notify_all()
        owner.worker.join(timeout=5)
        assert not owner.worker.is_alive()
    assert not before.failed
    assert owner.retired_cleanly
    assert before.handles == 0, "open CEL handles"
    assert before.outstanding == before.bytes == 0


CelOwnerFactory = Callable[[Settings], EvaluationThread]


@pytest.fixture
def make_cel_owner() -> Iterator[CelOwnerFactory]:
    with ExitStack() as scope:
        yield lambda settings: scope.enter_context(isolated_owner(settings))
