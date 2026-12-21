from collections.abc import Callable, Generator, Iterator
from contextlib import ExitStack, contextmanager
from threading import Event

import pytest

from kora.cel_eval.binding import load_binding
from kora.cel_eval.thread import EvaluationThread, Settings


class _IsolatedThread(EvaluationThread):
    def __init__(self, settings: Settings | None) -> None:
        self.retiring = Event()
        super().__init__(load_binding(), settings)

    def _step(self) -> bool:
        if self.retiring.is_set() and not self.snapshot().diagnostics:
            return False
        return super()._step()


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
        assert before.handles == before.outstanding == before.bytes == 0


CelOwnerFactory = Callable[[Settings], EvaluationThread]


@pytest.fixture
def make_cel_owner() -> Iterator[CelOwnerFactory]:
    with ExitStack() as scope:
        yield lambda settings: scope.enter_context(isolated_owner(settings))
