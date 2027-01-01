import asyncio
from collections.abc import Callable
from contextvars import Context


class ReviewLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        super().__init__()
        self.advance = 0.0
        self.deadlines: list[float] = []

    def time(self) -> float:
        return super().time() + self.advance

    def call_at(
        self,
        when: float,
        callback: Callable[..., object],
        *args: object,
        context: Context | None = None,
    ) -> asyncio.TimerHandle:
        self.deadlines.append(when)
        return super().call_at(when, callback, *args, context=context)
