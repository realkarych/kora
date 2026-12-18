import asyncio
import socket
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256

from kora.ir.vcs_ref_json import canonical_bytes
from kora.plugins.harness.pi.bridge_protocol import MAX_FRAME_BYTES, BridgeRefused
from kora.plugins.harness.pi.deployment import PiDeployment
from kora.protocols.identity import ProcessIdentity
from kora.protocols.lifetime import new_operation_id
from kora.protocols.time import Clock
from kora.runner.channels import BoundedChannel
from kora.runner.filesystem import DirectoryIdentity
from kora.runner.identity import NativeIdentityReader
from kora.runner.peers import kernel_source
from kora.runner.registry import Starting


@dataclass(frozen=True)
class QualificationOwner:
    path: str
    identity: ProcessIdentity


class PiQualification:
    def __init__(
        self,
        owner: QualificationOwner,
        entry: Starting,
        registry: DirectoryIdentity,
        supervisor: ProcessIdentity,
    ) -> None:
        self.owner = owner
        self.entry = entry
        self.registry = registry
        self.supervisor = supervisor
        self.used = False
        self.endpoint: socket.socket | None = None
        self.channel: BoundedChannel | None = None
        self.cutoff = 0
        self.sequence = 0
        self.revoked: Callable[[], None] | None = None
        self.watching = False

    async def claim(
        self,
        deployment: PiDeployment,
        cutoff: int,
        clock: Clock,
        revoked: Callable[[], None],
    ) -> None:
        if self.used or self.owner.identity != self.entry.submitter.process:
            raise BridgeRefused("stopped")
        self.used = True
        self.revoked = revoked
        self.cutoff = cutoff
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.endpoint = sock
        sock.setblocking(False)
        await asyncio.get_running_loop().sock_connect(sock, self.owner.path)
        if (
            kernel_source(NativeIdentityReader()).attest(sock, None)
            != self.owner.identity
        ):
            raise BridgeRefused("stopped")
        channel = BoundedChannel(sock, clock)
        challenge = canonical_bytes(
            {
                "id": new_operation_id(),
                "entry": self.entry.model_dump(mode="json"),
                "registry": self.registry.model_dump(mode="json"),
                "supervisor": self.supervisor.model_dump(mode="json"),
                "deployment": deployment.model_dump(mode="json"),
                "cutoff": str(cutoff),
            }
        )
        await channel.write_frame(challenge, cutoff)
        if await channel.read_frame(cutoff, 32) != sha256(challenge).digest():
            raise BridgeRefused("stopped")
        self.channel = channel
        self.watch()

    def watch(self) -> None:
        if self.endpoint is None or not self.current():
            raise BridgeRefused("stopped")

        asyncio.get_running_loop().add_reader(self.endpoint.fileno(), self.revoke)
        self.watching = True

    def unwatch(self) -> None:
        if self.watching and self.endpoint is not None:
            asyncio.get_running_loop().remove_reader(self.endpoint.fileno())
            self.watching = False

    def revoke(self) -> None:
        self.unwatch()
        if self.revoked is not None:
            self.revoked()

    def current(self) -> bool:
        sock = self.endpoint
        if sock is None or self.channel is None or self.channel.closed:
            return False
        try:
            sock.recv(1, socket.MSG_PEEK)
        except BlockingIOError:
            return True
        except OSError:
            return False
        return False

    async def relay(self, body: str) -> str:
        channel = self.channel
        if channel is None or not self.current() or self.sequence >= 6:
            raise BridgeRefused("stopped")
        self.unwatch()
        self.sequence += 1
        tag = new_operation_id().encode()
        await channel.write_frame(tag + body.encode(), self.cutoff)
        response = await channel.read_frame(self.cutoff, MAX_FRAME_BYTES)
        if response[:32] != tag:
            raise BridgeRefused("stopped")
        self.watch()
        return response[32:].decode()

    def close(self) -> None:
        self.unwatch()
        if self.channel is not None:
            self.channel.close()
        if self.endpoint is not None:
            self.endpoint.close()
