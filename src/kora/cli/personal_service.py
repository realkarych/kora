import fcntl
import os
import select
import signal
import socket
import stat
import sys
import threading
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import copy_context
from pathlib import Path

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


def _control(
    listener: socket.socket, done: socket.socket, root: int, data: int, proof: bytes
) -> None:
    while done not in select.select([done, listener], [], [])[0]:
        with listener.accept()[0] as channel:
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
                    os.killpg(os.getpgrp(), signal.SIGTERM)
                    return
            except (OSError, ValueError):
                continue


@contextmanager
def managed_service(directory: Path) -> Generator[None, None, None]:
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
        ):
            fcntl.flock(2, fcntl.LOCK_EX | fcntl.LOCK_NB)
            proof = binding(root, data, 2)
            listener.bind(str(endpoint))
            listener.listen(8)
            done, wake = socket.socketpair()
            with done, wake:
                worker = threading.Thread(
                    target=copy_context().run,
                    args=(_control, listener, done, root, data, proof),
                )
                worker.start()
                try:
                    yield
                finally:
                    wake.close()
                    worker.join()
    finally:
        endpoint.unlink(missing_ok=True)
        path.rmdir()
