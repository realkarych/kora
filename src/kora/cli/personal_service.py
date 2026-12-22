import errno
import fcntl
import os
import select
import signal
import socket
import stat
import sys
import threading
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from contextvars import copy_context
from pathlib import Path
from types import FrameType

from kora.client.personal import (
    DATA,
    binding,
    control_directory,
    private_descriptor,
    security,
    state_locked,
    state_root,
)


def _listening(endpoint: socket.socket) -> bool:
    if sys.platform == "darwin":
        return (
            endpoint.getsockopt(socket.IPPROTO_TCP, socket.TCP_CONNECTION_INFO, 1)
            == b"\x01"
        )
    return endpoint.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN) == 1


def _owns_service(port: int, data: int) -> bool:
    listener = locked = False
    expected = os.fstat(data)
    for number in os.listdir("/dev/fd"):
        if not number.isdecimal():
            continue
        descriptor = int(number)
        try:
            info = os.fstat(descriptor)
            if descriptor != data and os.path.samestat(info, expected):
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            if not stat.S_ISSOCK(info.st_mode):
                continue
            endpoint = socket.socket(fileno=descriptor)
            try:
                if (
                    endpoint.family == socket.AF_INET
                    and endpoint.getsockname() == ("127.0.0.1", port)
                    and _listening(endpoint)
                ):
                    listener = True
            finally:
                endpoint.detach()
        except OSError:
            continue
    return listener and locked


class ControlStatus:
    def __init__(self) -> None:
        self.stopping = threading.Event()
        self.backoff = threading.Event()


def _control(
    listener: socket.socket,
    done: socket.socket,
    root: int,
    data: int,
    proof: bytes,
    status: ControlStatus,
) -> bool:
    while True:
        try:
            if done in select.select([done, listener], [], [])[0]:
                return done.recv(1) == b"S"
            channel, _ = listener.accept()
        except (InterruptedError, ConnectionAbortedError, BlockingIOError):
            continue
        except OSError as error:
            if error.errno not in (errno.EMFILE, errno.ENFILE):
                return True
            status.backoff.set()
            try:
                if select.select([done], [], [], 0.1)[0]:
                    return done.recv(1) == b"S"
            finally:
                status.backoff.clear()
            continue
        with channel:
            try:
                channel.settimeout(1)
                request = channel.recv(len(proof) + 2, socket.MSG_WAITALL)
                if (
                    len(request) != len(proof) + 2
                    or request[:-2] != proof
                    or not state_locked(root)
                    or not _owns_service(int.from_bytes(request[-2:], "big"), data)
                ):
                    continue
                channel.sendall(b"+")
                if channel.recv(1) == b"S":
                    return True
            except (OSError, ValueError):
                continue


@contextmanager
def _shutdown_guard(
    wake: socket.socket,
) -> Generator[Callable[[int, FrameType | None], None], None, None]:
    requested = False

    def defer(number: int, frame: FrameType | None) -> None:
        nonlocal requested
        if not requested:
            requested = True
            wake.sendall(b"S")

    with ExitStack() as signals:
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            previous = signal.signal(number, defer)
            signals.callback(signal.signal, number, previous)
        try:
            yield defer
        finally:
            requested = True


@contextmanager
def managed_service(
    directory: Path, expected: str
) -> Generator[ControlStatus, None, None]:
    if os.getsid(0) != os.getpid():
        os.setsid()
    identity = security().identify(os.getpid())
    if identity is None:
        raise ValueError("Missing personal service identity")
    path = control_directory(identity)
    endpoint = path / "control"
    path.mkdir(mode=0o700)
    try:
        with (
            private_descriptor(path, directory=True),
            state_root(directory) as root,
            private_descriptor(DATA, parent=root, directory=True) as data,
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
            ExitStack() as working_directory,
        ):
            proof = binding(root, data, 2)
            if proof.hex() != expected:
                raise ValueError("Personal state changed during startup")
            previous = os.open(".", os.O_RDONLY | os.O_DIRECTORY)
            working_directory.callback(os.close, previous)
            working_directory.callback(os.fchdir, previous)
            os.fchdir(root)
            fcntl.flock(2, fcntl.LOCK_EX | fcntl.LOCK_NB)
            listener.bind(str(endpoint))
            listener.listen(8)
            listener.setblocking(False)
            done, wake = socket.socketpair()
            status = ControlStatus()
            with done, wake, _shutdown_guard(wake) as defer:

                def monitor() -> None:
                    try:
                        stop = _control(listener, done, root, data, proof, status)
                    except (OSError, ValueError):
                        stop = True
                    if not stop:
                        return
                    status.stopping.set()
                    while signal.getsignal(signal.SIGTERM) is defer:
                        if (
                            select.select([done], [], [], 0.05)[0]
                            and done.recv(1) != b"S"
                        ):
                            return
                    os.killpg(os.getpgrp(), signal.SIGTERM)

                worker = threading.Thread(target=copy_context().run, args=(monitor,))
                worker.start()
                try:
                    yield status
                finally:
                    wake.sendall(b"Q")
                    worker.join()
    finally:
        endpoint.unlink(missing_ok=True)
        path.rmdir()
