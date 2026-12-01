import asyncio
import json
import os
import sys
from contextlib import AsyncExitStack, ExitStack, closing
from pathlib import Path

from pydantic import ValidationError

from kora.client import ApiError, ClientError, KoraClient
from kora.client.network import DirectBackend, UnixDestination
from kora.client.transport import COMPONENT
from kora.ir.json import JsonObject
from kora.models.workers import WorkerRegistration
from kora.observability import (
    Level,
    LoggingSettings,
    ProcessDiagnostics,
    configure_process,
)
from kora.runner.channels import ChannelError
from kora.runner.filesystem import DirectoryAnchor
from kora.runner.native_io import NativeExecutor
from kora.standalone.private_worker_unix import (
    CLOCK,
    ApiSite,
    receive_bootstrap,
    verified_destination,
)

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.api.private_registration_support import (
    PHASE_TIMEOUT,
    WorkerCall,
    worker_fifos,
)
from tests.client.private_worker_unix_child import (
    DIAGNOSTICS,
    Connected,
    advance_tcp_selector,
    descriptor_closed,
    receive_line,
    send_line,
)


def changed(body: WorkerRegistration, change: str | None) -> WorkerRegistration:
    match change:
        case "group":
            return body.model_copy(
                update={
                    "process": body.process.model_copy(
                        update={"leads_group": not body.process.leads_group}
                    )
                }
            )
        case "domain":
            return body.model_copy(update={"execution_domain_id": "other-domain"})
        case "capacity":
            return body.model_copy(update={"capacity": 2})
        case _:
            return body


async def raw_request(
    caller: WorkerCall,
    body: WorkerRegistration,
    bearer: str,
    destination: UnixDestination,
) -> JsonObject:
    payload = body.model_dump_json().encode()
    header = (
        "POST /api/v1/workers HTTP/1.1\r\n"
        "Host: 127.0.0.1\r\nContent-Type: application/json\r\n"
        f"Authorization: Bearer {bearer}\r\nContent-Length: {len(payload)}\r\n\r\n"
    ).encode()
    stream = await DirectBackend(destination).connect_unix_socket(destination.path)
    try:
        async with asyncio.timeout(PHASE_TIMEOUT):
            match caller.operation:
                case "pipeline":
                    await stream.write((header + payload) * 2)
                case "partial_headers":
                    await stream.write(header[:-3])
                case "partial_body":
                    await stream.write(header + payload[:1])
                case _:
                    raise AssertionError("not a raw HTTP operation")
            incoming = bytearray()
            while chunk := await stream.read(65536):
                incoming.extend(chunk)
            return {"responses": incoming.count(b"HTTP/1.1 "), "eof": True}
    finally:
        await stream.aclose()


async def run_request(
    caller: WorkerCall,
    body: WorkerRegistration,
    bearer: str,
    site: ApiSite,
    diagnostics: ProcessDiagnostics,
) -> JsonObject:
    connected = Connected(caller.cancel)
    native = NativeExecutor(1, 1)
    result: JsonObject
    async with AsyncExitStack() as clients:
        async with verified_destination(
            site if caller.site is None else caller.site.bind(site),
            native,
            connected.observe,
        ) as destination:
            client = await clients.enter_async_context(
                KoraClient(
                    "http://127.0.0.1",
                    bearer,
                    _unix=destination,
                    diagnostics=diagnostics,
                )
            )
            try:
                if caller.operation != "register":
                    return await raw_request(caller, body, bearer, destination)
                request = asyncio.create_task(
                    client.register_worker(changed(body, caller.change))
                )
                if caller.cancel:
                    try:
                        await asyncio.wait_for(connected.arrived.wait(), 5)
                        request.cancel()
                        await advance_tcp_selector()
                        assert not request.done()
                        assert connected.sockets[0].fileno() >= 0
                    finally:
                        connected.release.set()
                receipt = await request
                result = {"receipt": receipt.model_dump_json()}
            except ApiError as error:
                result = {
                    "code": error.code,
                    "request_id": error.correlation.request_id,
                }
            except ClientError as error:
                result = {
                    "code": error.code,
                    "reason": error.reason.value,
                    "outcome": error.outcome.value,
                    "request_id": error.correlation.request_id,
                }
            except asyncio.CancelledError:
                if not caller.cancel:
                    raise
                result = {"cancelled": True}
            assert not native.jobs
            assert all(endpoint.fileno() < 0 for endpoint in connected.sockets)
            result["sockets"] = len(connected.sockets)
        assert native.joined
    return result


async def main() -> None:
    with (
        closing(DirectoryAnchor.open_path(Path.cwd())) as anchor,
        worker_fifos(anchor) as channels,
        ExitStack() as owned,
    ):
        descriptor = os.open(
            DIAGNOSTICS,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=anchor.descriptor,
        )
        owned.callback(os.close, descriptor)
        diagnostics = configure_process(
            COMPONENT,
            LoggingSettings(level=Level.DEBUG),
            "private-registration-worker",
            CLOCK.now,
            descriptor,
        )
        owned.callback(diagnostics.shutdown)
        command, output = channels
        await send_line(output, b'{"kind":"worker_started"}')
        try:
            boot = await receive_bootstrap(lambda: None)
        except (ChannelError, TimeoutError, OSError):
            assert descriptor_closed(0)
            assert descriptor_closed(1)
            await send_line(output, b'{"kind":"bootstrap_refused"}')
            return
        assert descriptor_closed(0)
        assert descriptor_closed(1)
        async with asyncio.timeout(PHASE_TIMEOUT * 2):
            for stage in ("first", "replay", "finish"):
                incoming = await receive_line(command)
                if incoming in (b"finish", b"stop"):
                    await send_line(output, b'{"kind":"worker_finished"}')
                    return
                if stage == "finish":
                    raise OSError("private worker control refused")
                call = WorkerCall.model_validate_json(incoming)
                if call.stage != stage:
                    raise OSError("private worker control refused")
                reply = await run_request(
                    call, boot.worker, boot.bearer, boot.site, diagnostics
                )
                await send_line(output, json.dumps(reply).encode("utf-8"))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (ChannelError, EOFError, OSError, TimeoutError, ValidationError):
        sys.stderr.write("private registration worker refused\n")
        raise SystemExit(1) from None
