import json

import pytest

from kora.api.errors import definitive_error
from kora.models.errors import ApiErrorCode
from tests.cli.process import kora
from tests.client.support import CREDENTIAL, Reader, Writer, peer, read_request, reply
from tests.support.observability import ProcessResult

RUN = "run_" + "1" * 26
SET_DEFAULT = [
    "set-default",
    "feedback",
    "--graph-version",
    "gv_" + "2" * 26,
    "--expected-graph-version",
    "gv_" + "3" * 26,
]


async def cli_outputs(
    command: list[str], body: bytes, status: bytes = b"HTTP/1.1 200 OK"
) -> tuple[ProcessResult, ProcessResult]:
    async def handle(reader: Reader, writer: Writer) -> None:
        await read_request(reader)
        reply(writer, body, status)

    async with peer(handle) as api:
        env = {
            "KORA_URL": api.url,
            "KORA_NAMESPACE": "default",
            "KORA_TOKEN": CREDENTIAL,
        }
        human = await kora(command, env)
        machine = await kora([*command, "--json"], env)
    return human, machine


@pytest.mark.asyncio
async def test_events_show_only_present_node_and_attempt_ids() -> None:
    node = "node_" + "2" * 26
    attempt = "att_" + "3" * 26
    at = "2026-12-18T09:00:00.000000Z"
    event = {
        "at": at,
        "actor": {"kind": "system", "component": "scheduler"},
        "run_id": RUN,
        "node_instance_id": None,
        "attempt_id": None,
    }
    first, second, third, fourth, fifth = ("event_" + digit * 26 for digit in "76543")
    page = {
        "graph": "report",
        "graph_version_id": "gv_" + "4" * 26,
        "graph_version_number": 2,
        "items": [
            {**event, "id": first, "kind": "run.started"},
            {**event, "id": second, "kind": "node.ready", "node_instance_id": node},
            {
                **event,
                "id": third,
                "kind": "attempt.started",
                "node_instance_id": node,
                "attempt_id": attempt,
            },
            {
                **event,
                "id": fourth,
                "kind": "branch.selected",
                "node_instance_id": node,
                "node_path": "choose",
                "selected_targets": ["rank", "notify"],
            },
            {
                **event,
                "id": fifth,
                "kind": "attempt.failed",
                "node_instance_id": node,
                "attempt_id": attempt,
                "node_path": "rank",
                "reason": "unknown_message_id",
            },
        ],
        "next_cursor": "more",
        "observed_at": at,
    }

    human, machine = await cli_outputs(["events", RUN], json.dumps(page).encode())

    assert human.code == machine.code == 0
    assert human.stdout.decode().splitlines() == [
        f"{at} {first} run.started scheduler",
        f"{at} {second} node.ready scheduler {node}",
        f"{at} {third} attempt.started scheduler {node} {attempt}",
        f"{at} {fourth} branch.selected scheduler {node} "
        "node=choose targets=rank, notify",
        f"{at} {fifth} attempt.failed scheduler {node} {attempt} "
        "node=rank reason=unknown_message_id",
        "Next cursor more",
    ]
    assert json.loads(machine.stdout) == page


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "code", "status", "hint"),
    [
        (
            ["result", RUN],
            ApiErrorCode.NOT_FOUND,
            b"HTTP/1.1 404 Not Found",
            b"Check the run status with kora runs or kora events. "
            b"Saved results require a successful run and transcript access.\n",
        ),
        (
            SET_DEFAULT,
            ApiErrorCode.CONFLICT,
            b"HTTP/1.1 409 Conflict",
            b"Check the active default with kora launchable-graphs before retrying.\n",
        ),
        (SET_DEFAULT, ApiErrorCode.NOT_FOUND, b"HTTP/1.1 404 Not Found", b""),
        (["result", RUN], ApiErrorCode.CONFLICT, b"HTTP/1.1 409 Conflict", b""),
    ],
)
async def test_api_hints_are_command_specific_and_only_on_human_stderr(
    command: list[str], code: ApiErrorCode, status: bytes, hint: bytes
) -> None:
    error = definitive_error(code, request_id="req_saved")
    body = error.model_dump_json(indent=2).encode()

    human, machine = await cli_outputs(command, body, status)

    assert human.code == machine.code == 1
    assert human.stdout == machine.stdout == body + b"\n"
    assert human.stderr == hint
    assert machine.stderr == b""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "phrases"),
    [
        (["deploy"], ["without external command files"]),
        (
            ["trigger"],
            [
                "--idempotency-key",
                "original pending receipt",
                "kora runs or kora events",
            ],
        ),
        (
            ["webhook", "set"],
            ["WEBHOOK_<binding_id>", "mode 0600", "KORA_API_WEBHOOK_SECRETS"],
        ),
    ],
)
async def test_operator_help(command: list[str], phrases: list[str]) -> None:
    arguments = [*command, "--help"]

    result = await kora(arguments, {})

    assert result.code == 0
    help_text = " ".join(result.stdout.decode().split())
    for phrase in phrases:
        assert phrase in help_text
