import asyncio
import os
import signal
from collections.abc import Generator
from contextlib import ExitStack, contextmanager


def _drain_wakeup(descriptor: int) -> None:
    while True:
        try:
            if not os.read(descriptor, 4096):
                return
        except BlockingIOError:
            return


@contextmanager
def own_signal_wakeup(loop: asyncio.AbstractEventLoop) -> Generator[None]:
    with ExitStack() as cleanup:
        receiver, sender = os.pipe()
        cleanup.callback(os.close, receiver)
        cleanup.callback(os.close, sender)
        os.set_blocking(receiver, False)
        os.set_blocking(sender, False)
        loop.add_reader(receiver, _drain_wakeup, receiver)
        cleanup.callback(loop.remove_reader, receiver)
        previous = signal.set_wakeup_fd(sender, warn_on_full_buffer=False)
        cleanup.callback(signal.set_wakeup_fd, previous)
        yield
