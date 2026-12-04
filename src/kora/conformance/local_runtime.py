import os
import socket
import sys
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from kora.protocols.lifetime import (
    LocalRuntimeLaunch,
    LocalRuntimeRegistration,
    ProcessDomain,
    new_operation_id,
)
from kora.protocols.time import Clock
from kora.runner.channels import (
    BoundedChannel,
    ChannelError,
    ChannelFailure,
    DescriptorReadiness,
    wait_future,
)
from kora.runner.filesystem import (
    DirectoryAnchor,
    FilesystemError,
    open_private_directory,
)
from kora.runner.gate import LOCAL_SUPERVISOR_MODULE, SupervisorDescriptors
from kora.runner.registry import READY, Registry, Running


def verified_launch(request: LocalRuntimeLaunch, directory: DirectoryAnchor) -> bool:
    launch = request.launch
    binding = request.binding
    if (
        len(launch.argv) != 8
        or launch.executable != sys.executable
        or launch.argv[:4] != (sys.executable, "-I", "-m", LOCAL_SUPERVISOR_MODULE)
        or launch.argv[5:]
        != (binding.attempt_id, binding.execution_domain_id, binding.launch_nonce)
        or launch.working_directory_resource_id != binding.state_root_resource_id
        or launch.domain is not ProcessDomain.DETACHED
    ):
        return False
    root = DirectoryAnchor.open_path(Path(launch.argv[4]))
    try:
        return root.identity == directory.identity
    finally:
        root.close()


class LocalSupervisor:
    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.reader: int | None = None
        self.channel: BoundedChannel | None = None
        self.socket_directory: DirectoryAnchor | None = None
        self.socket_name: str | None = None
        self.activated = False

    @contextmanager
    def launch(self) -> Generator[SupervisorDescriptors]:
        with ExitStack() as child, ExitStack() as parent:
            reading, writing = os.pipe()
            child.callback(os.close, writing)
            parent.callback(os.close, reading)
            os.set_blocking(reading, False)
            outside, inside = socket.socketpair()
            child.callback(inside.close)
            parent.callback(outside.close)
            self.channel = BoundedChannel(outside, self.clock)
            self.reader = reading
            parent.pop_all()
            yield SupervisorDescriptors(writing, inside.fileno())

    async def ready(self, deadline: int) -> None:
        reader = self.reader
        if reader is None:
            raise ChannelError(ChannelFailure.CLOSED)
        try:
            for expected in (READY, b""):
                choosing = DescriptorReadiness(reader, writing=False)
                try:
                    await wait_future(choosing.ready, deadline, self.clock)
                    if os.read(reader, 1) != expected:
                        raise ChannelError(ChannelFailure.MALFORMED)
                finally:
                    choosing.close()
        finally:
            if self.reader == reader:
                self.reader = None
                os.close(reader)

    def bind_socket(
        self, root: DirectoryAnchor, registration: LocalRuntimeRegistration
    ) -> None:
        binding = registration.binding
        directory = open_private_directory(root, "registry")
        try:
            registry = Registry(
                directory, binding.execution_domain_id, new_operation_id
            )
            entry = registry.entry(registry.key(binding.attempt_id))
        finally:
            directory.close()
        if (
            not isinstance(entry, Running)
            or entry.request_digest != binding.request_digest
            or entry.runner != registration.runner.process
        ):
            raise ChannelError(ChannelFailure.MALFORMED)
        address = Path(entry.socket_path)
        self.socket_directory = DirectoryAnchor.open_path(address.parent)
        self.socket_name = address.name

    def socket_closed(self) -> bool:
        directory, name = self.socket_directory, self.socket_name
        if directory is None or name is None:
            return not self.activated
        if directory.closed:
            return True
        try:
            directory.verify()
            os.stat(name, dir_fd=directory.descriptor, follow_symlinks=False)
        except FileNotFoundError:
            return True
        except (OSError, FilesystemError):
            return False
        return False

    def stop(self) -> None:
        if self.channel is not None:
            self.channel.close()

    def close(self) -> None:
        self.stop()
        if self.reader is not None:
            os.close(self.reader)
            self.reader = None
        if self.socket_directory is not None:
            self.socket_directory.close()
