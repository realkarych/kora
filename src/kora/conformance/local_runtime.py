import os
import socket
import sys
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from pydantic import ValidationError

from kora.plugins.runtime.local.pi_read_stage import (
    PI_READ_STAGE,
    PI_READ_STAGE_ENV,
    PiReadBootstrap,
)
from kora.plugins.runtime.local.spawn import (
    Readiness,
    read_readiness,
    readiness_pipe,
    runner_environment,
)
from kora.protocols.lifetime import LocalRuntimeLaunch, ProcessDomain
from kora.protocols.time import Clock
from kora.runner.channels import BoundedChannel, ChannelError, ChannelFailure
from kora.runner.filesystem import DirectoryIdentity
from kora.runner.gate import LOCAL_SUPERVISOR_MODULE, SupervisorDescriptors
from kora.runner.registry import CONFORMANCE_REGISTRY_ENV, READY


def verified_registry(
    request: LocalRuntimeLaunch, *, staged: bool = False
) -> DirectoryIdentity | None:
    launch = request.launch
    binding = request.binding
    environment = {item.name: item.value for item in launch.environment}
    supplied_registry = environment.pop(CONFORMANCE_REGISTRY_ENV, None)
    if staged and environment.pop(PI_READ_STAGE_ENV, None) != PI_READ_STAGE:
        return None
    if not (
        launch.executable == sys.executable
        and launch.argv[:4] == (sys.executable, "-I", "-m", LOCAL_SUPERVISOR_MODULE)
        and launch.argv[5:]
        == (binding.attempt_id, binding.execution_domain_id, binding.launch_nonce)
        and launch.working_directory_resource_id == binding.state_root_resource_id
        and launch.domain is ProcessDomain.DETACHED
        and launch.stdout is launch.stderr is None
        and environment == runner_environment(sys.platform, Path(launch.argv[4]))
        and supplied_registry is not None
        and len(supplied_registry) <= 512
    ):
        return None
    try:
        registry = DirectoryIdentity.model_validate_json(supplied_registry)
    except ValidationError:
        return None
    return registry if registry.name == "registry" else None


class LocalSupervisor:
    def __init__(
        self, clock: Clock, request_digest: str, stage: PiReadBootstrap | None
    ) -> None:
        self.clock = clock
        self.stage = stage
        self.request_digest = request_digest
        self.reader: int | None = None
        self.channel: BoundedChannel | None = None
        self.endpoint: socket.socket | None = None
        self.confirmed = False
        self.activated = False

    @contextmanager
    def launch(self) -> Generator[SupervisorDescriptors]:
        with ExitStack() as child, ExitStack() as parent:
            reading, writing = readiness_pipe()
            child.callback(os.close, writing)
            parent.callback(os.close, reading)
            outside, inside = socket.socketpair()
            child.callback(inside.close)
            parent.callback(outside.close)
            self.endpoint = outside
            self.channel = BoundedChannel(outside, self.clock)
            self.reader = reading
            parent.pop_all()
            yield SupervisorDescriptors(
                writing,
                inside.fileno(),
                self.request_digest,
                None if self.stage is None else PI_READ_STAGE,
            )

    async def ready(self, deadline: int) -> None:
        reader, self.reader = self.reader, None
        if reader is None:
            raise ChannelError(ChannelFailure.CLOSED)
        try:
            for expected in (READY, b""):
                outcome = await read_readiness(reader, self.clock, deadline, expected)
                if outcome is not Readiness.READY:
                    raise ChannelError(ChannelFailure.MALFORMED)
        finally:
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
