import os
import socket
import sys
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from kora.plugins.runtime.local.spawn import runner_environment
from kora.protocols.lifetime import LocalRuntimeLaunch, ProcessDomain
from kora.protocols.time import Clock
from kora.runner.channels import (
    BoundedChannel,
    ChannelError,
    ChannelFailure,
    DescriptorReadiness,
    wait_future,
)
from kora.runner.gate import LOCAL_SUPERVISOR_MODULE, SupervisorDescriptors
from kora.runner.registry import READY


def verified_launch(request: LocalRuntimeLaunch) -> bool:
    launch = request.launch
    binding = request.binding
    return (
        len(launch.argv) == 8
        and launch.executable == sys.executable
        and launch.argv[:4] == (sys.executable, "-I", "-m", LOCAL_SUPERVISOR_MODULE)
        and launch.argv[5:]
        == (binding.attempt_id, binding.execution_domain_id, binding.launch_nonce)
        and launch.working_directory_resource_id == binding.state_root_resource_id
        and launch.domain is ProcessDomain.DETACHED
        and launch.stdout is launch.stderr is None
        and {item.name: item.value for item in launch.environment}
        == runner_environment(sys.platform, Path(launch.argv[4]))
    )


class LocalSupervisor:
    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.reader: int | None = None
        self.channel: BoundedChannel | None = None
        self.endpoint: socket.socket | None = None
        self.confirmed = False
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
            self.endpoint = outside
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

    def stop(self) -> None:
        endpoint, self.endpoint = self.endpoint, None
        if endpoint is not None:
            try:
                endpoint.shutdown(socket.SHUT_WR)
            except OSError:
                if self.channel is not None:
                    self.channel.close()

    def close(self) -> None:
        if self.channel is not None:
            self.channel.close()
        if self.reader is not None:
            os.close(self.reader)
            self.reader = None
