import json
import os
import stat
import sys
from collections.abc import Mapping
from hashlib import sha256
from pathlib import Path

import typer
from pydantic import ValidationError

from kora.cli.filters import check_namespace, check_path_id
from kora.cli.graphs import report
from kora.cli.output import invalid_argument
from kora.cli.run_cancellation import FINISHED
from kora.client.extension_files import (
    MODULE_BYTES,
    SECRET_BYTES,
    binding_file,
    provision,
)
from kora.client.personal import personal_directory
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    read_client_settings,
    read_namespace,
)
from kora.client.transport import SignalledRun, TriggeredRun
from kora.ir.structured_json import (
    StructuredOutputValidationError,
    decode_json,
    encode_snapshot,
)
from kora.models.graphs import OpaqueObject
from kora.models.run_cancellation import SignalRequest
from kora.models.runs import TriggerRequest
from kora.observability import ProcessDiagnostics
from kora.protocols.trigger import MAX_WEBHOOK_BYTES, PollItem


def install_command(
    environment: Mapping[str, str],
    version: str,
    node: str,
    module: Path | None,
    alias: str | None,
    remove: bool,
    as_json: bool,
) -> None:
    try:
        if (
            not version.startswith("gv_")
            or module is not None
            and (remove or alias is not None)
        ):
            raise ValueError()
        name = binding_file(version[3:], node, alias)
        value = None
        result = {
            "version": version,
            "node": node,
            "action": "removed" if remove else "installed",
        }
        if alias is not None:
            result["alias"] = alias
            if not remove:
                if sys.stdin.isatty():
                    invalid_argument("Pipe a single secret on stdin.", as_json)
                value = sys.stdin.buffer.read(SECRET_BYTES + 2).removesuffix(b"\n")
                if (
                    not 1 <= len(value) <= SECRET_BYTES
                    or not value.decode().isprintable()
                ):
                    raise ValueError()
        elif module is not None:
            fd = os.open(module, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError()
                value = stream.read(MODULE_BYTES + 1)
            if not 0 < len(value) <= MODULE_BYTES or b"\x00" in value:
                raise ValueError()
            value.decode()
            result["sha256"] = sha256(value).hexdigest()
        elif not remove:
            raise ValueError()
        provision(personal_directory(environment), name, value)
    except (OSError, ValueError):
        invalid_argument(
            "Check the private Personal directory, graph version, node and input.",
            as_json,
        )
    typer.echo(json.dumps(result) if as_json else " ".join(result.values()))


def signal_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    run: str,
    node: str,
    event: str,
    namespace: str | None,
    as_json: bool,
) -> None:
    check_path_id("run_id", run, as_json)
    check_namespace(namespace, as_json)
    try:
        body = SignalRequest.model_validate(
            {
                "node": node,
                "event": event,
                "payload": decode_json(sys.stdin.buffer.read(16385), max_bytes=16384),
            }
        )
    except (ValidationError, StructuredOutputValidationError, OSError):
        invalid_argument(
            "Pass a node, event and a JSON object up to 16 KiB on stdin.", as_json
        )

    async def call() -> SignalledRun:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        async with settings.client(diagnostics) as client:
            return await client.signal_run(
                read_namespace(environment, namespace), run, body
            )

    report(
        diagnostics,
        FINISHED,
        call,
        as_json,
        lambda result: f"{result.response.run_id} received {result.response.event}",
        lambda result: result.document,
    )


def poll_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    graph: str,
    version: str,
    sender: str,
    namespace: str | None,
    as_json: bool,
) -> None:
    check_namespace(namespace, as_json)
    try:
        raw = sys.stdin.buffer.read(MAX_WEBHOOK_BYTES + 1)
        if len(raw) > MAX_WEBHOOK_BYTES:
            raise ValueError()
        item = PollItem.model_validate(decode_json(raw, max_bytes=MAX_WEBHOOK_BYTES))
        if item.event.sender != sender:
            raise ValueError()
        request = TriggerRequest(
            params=OpaqueObject(item.event.params), graph_version=version
        )
    except (OSError, ValueError, StructuredOutputValidationError):
        invalid_argument("Check the poll item, sender and version.", as_json)
    key = sha256(
        encode_snapshot(["kora.personal.poll.v1", sender, item.event.delivery_key])
    ).hexdigest()

    async def call() -> TriggeredRun:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        async with settings.client(diagnostics) as client:
            return await client.trigger(
                read_namespace(environment, namespace), graph, request, key
            )

    report(
        diagnostics,
        FINISHED,
        call,
        as_json,
        lambda result: result.response.run_id or "skipped",
        lambda result: result.document,
    )
