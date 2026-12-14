import asyncio
import json
import os
import sys
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from kora.ir.json import JsonObject, parse_json_object
from kora.models.workers import WorkerRegistration
from kora.protocols.identity_records import ProcessIdentity
from kora.runner.filesystem import DirectoryAnchor, DirectoryIdentity
from kora.standalone.private_worker_unix import ApiSite, FixtureRole
from tests.client.private_worker_unix_child import (
    COMMAND,
    RESULT,
    open_fifo,
    receive_line,
)

WORKER_ENTRY = Path(__file__).with_name("private_registration_worker.py")
LAUNCHER_ENTRY = Path(__file__).with_name("private_registration_launcher.py")
API_ENTRY = Path(__file__).with_name("private_registration_api.py")
API_PEER_VERIFIED = "api_peer_verified"
OWNER = "private-authentication-owner-original-registration"
PHASE_TIMEOUT = 20
WORKER_STDERR = "worker.stderr"
ROLE = FixtureRole(Path(sys.executable), WORKER_ENTRY)


class SocketSite(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str
    directory: DirectoryIdentity
    socket: DirectoryIdentity

    def bind(self, original: ApiSite) -> ApiSite:
        return ApiSite(
            generation=original.generation,
            api=original.api,
            path=self.path,
            directory=self.directory,
            socket=self.socket,
        )


class WorkerCall(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    operation: Literal[
        "register", "bundled", "pipeline", "partial_headers", "partial_body"
    ]
    stage: Literal["first", "replay"] = "first"
    change: Literal["group", "domain", "capacity"] | None = None
    site: SocketSite | None = None
    cancel: bool = False
    report_peer_verification: bool = False


def registration(process: ProcessIdentity) -> WorkerRegistration:
    return WorkerRegistration(
        name=OWNER,
        incarnation_id="private-registration-incarnation",
        runtime="local",
        execution_domain_id="private-registration-domain",
        version=ROLE.version,
        capacity=1,
        process=process,
    )


def registration_http(
    body: WorkerRegistration, bearer: str, *, close: bool = False
) -> tuple[bytes, bytes]:
    payload = body.model_dump_json().encode()
    close_header = "Connection: close\r\n" if close else ""
    header = (
        "POST /api/v1/workers HTTP/1.1\r\n"
        "Host: 127.0.0.1\r\nContent-Type: application/json\r\n"
        f"{close_header}Authorization: Bearer {bearer}\r\n"
        f"Content-Length: {len(payload)}\r\n\r\n"
    ).encode()
    return header, payload


def publish(**record: object) -> None:
    sys.stdout.write(json.dumps(record, separators=(",", ":")) + "\n")
    sys.stdout.flush()


async def record(descriptor: int) -> JsonObject:
    async with asyncio.timeout(PHASE_TIMEOUT):
        parsed: object = json.loads(await receive_line(descriptor))
        return parse_json_object(parsed)


@contextmanager
def worker_fifos(anchor: DirectoryAnchor) -> Generator[tuple[int, int]]:
    command = open_fifo(anchor, COMMAND, os.O_RDONLY)
    try:
        result = open_fifo(anchor, RESULT, os.O_WRONLY)
        try:
            yield command, result
        finally:
            os.close(result)
    finally:
        os.close(command)
