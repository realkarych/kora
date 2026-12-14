import asyncio
import os
import signal
import socket
import sys
from contextlib import closing
from pathlib import Path

from kora.runner.channels import ChannelError
from kora.runner.filesystem import DirectoryAnchor
from kora.runner.identity import NativeIdentityReader
from kora.runner.peers import live_identity
from kora.standalone.private_registration import (
    Bound,
    Check,
    Enrollment,
    Launcher,
    Live,
    Marker,
    control_channel,
    read,
    write,
)
from kora.standalone.private_worker_unix import (
    CLOCK,
    STARTUP_NS,
    OriginalWorker,
    WorkerBootstrap,
    gated_worker,
)

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.api.private_registration_support import (
    ROLE,
    publish,
    record,
    registration,
)
from tests.client.private_worker_unix_child import receive_line
from tests.client.test_private_worker_unix import OpenDescriptor

SERVICE = "private-authentication-credential-original-registration"
ALTERNATE = "private-authentication-credential-alternate-registration"


async def stale_observation(owner: Launcher) -> None:
    cutoff = CLOCK.monotonic_ns() + 5_000_000_000
    check = await read(owner.control, Check.model_validate, cutoff)
    wrong = check.model_copy(update={"ordinal": check.ordinal + 1})
    await write(
        owner.control,
        Live(kind="live", version=1, check=wrong, worker=owner.worker.process),
        cutoff,
    )


async def incomplete_bootstrap(original: OriginalWorker) -> None:
    original.writer.write(b"\x00\x00\x00\x02{")
    await original.writer.drain()
    original.writer.write_eof()
    assert await original.reader.read(1) == b""
    original.writer.close()
    await original.writer.wait_closed()


async def main(descriptor: int, root: Path, variant: str) -> None:
    os.set_blocking(0, False)
    cutoff = CLOCK.monotonic_ns() + STARTUP_NS
    endpoint = socket.socket(fileno=descriptor)
    with (
        closing(control_channel(endpoint)) as control,
        closing(DirectoryAnchor.open_path(root)) as directory,
    ):
        bound = await read(control, Bound.model_validate, cutoff)
        async with gated_worker(directory, ROLE, cutoff_ns=cutoff) as original:
            body = registration(original.process)
            publish(
                kind="bound",
                site=bound.site.model_dump(mode="json"),
                worker=original.process.model_dump(mode="json"),
            )
            enrollment = await record(0)
            assert enrollment["kind"] == "enroll"
            token = enrollment["token"]
            assert isinstance(token, str)
            enroll = Enrollment(
                version=1,
                kind="enroll",
                generation=bound.site.generation
                if variant != "generation"
                else "wrong",
                launcher=live_identity(NativeIdentityReader(), os.getpid()),
                worker=body,
                uid=os.getuid() if variant != "enrollment" else os.getuid() + 1,
                token=token,
            )
            await write(control, enroll, cutoff)
            if variant in ("generation", "enrollment"):
                await incomplete_bootstrap(original)
                assert await original.reap() == 0
                publish(kind="enrollment_refused")
                return
            try:
                listening = await read(control, Marker.model_validate, cutoff)
            except ChannelError:
                if variant not in ("directory_mode", "path_replaced"):
                    raise
                await incomplete_bootstrap(original)
                assert await original.reap() == 0
                publish(kind="enrollment_refused")
                return
            assert listening.kind == "listening"
            assert listening.generation == bound.site.generation
            endpoint_stdio: object = original.writer.get_extra_info("socket")
            assert isinstance(endpoint_stdio, OpenDescriptor)
            assert endpoint_stdio.fileno() >= 0
            if variant == "short":
                await incomplete_bootstrap(original)
                assert endpoint_stdio.fileno() < 0
                assert await original.reap() == 0
                publish(kind="short_reaped")
                return
            await original.bootstrap(
                WorkerBootstrap(
                    format="worker-registration/1",
                    site=bound.site,
                    worker=body,
                    bearer=ALTERNATE if variant == "alternate" else SERVICE,
                )
            )
            assert original.writer.is_closing()
            assert original.reader.at_eof()
            assert endpoint_stdio.fileno() < 0
            publish(kind="bootstrapped")
            owner = Launcher(control, bound.site.generation, original)
            answer = None
            stale_pending = variant == "stale"
            if variant not in ("missing", "stale"):
                answer = asyncio.create_task(owner.answer())
            reaped: int | None = None
            try:
                while True:
                    command = await receive_line(0)
                    if command == b"stop":
                        await owner.stop()
                        publish(kind="stopped")
                    elif command == b"release_stale" and stale_pending:
                        stale_pending = False
                        await stale_observation(owner)
                    elif command in (b"worker_exit", b"worker_exit_keep"):
                        assert reaped is None
                        original.owner.signal(signal.SIGKILL)
                        reaped = await original.reap()
                        if command == b"worker_exit":
                            break
                        publish(kind="worker_exited", status=reaped)
                    else:
                        assert command == b"reap"
                        break
                publish(
                    kind="reaped",
                    status=await original.reap() if reaped is None else reaped,
                )
            finally:
                control.close()
                if answer is not None:
                    await answer


if __name__ == "__main__":
    try:
        asyncio.run(main(int(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]))
    except (ChannelError, EOFError, OSError, TimeoutError):
        publish(kind="refused")
        raise SystemExit(1) from None
