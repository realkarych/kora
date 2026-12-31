import asyncio
import hashlib
import json
import signal
import sys
from pathlib import Path

import pytest

from kora.__main__ import main
from kora.api.errors import (
    DependencyRetryContext,
    definitive_error,
    dependency_unavailable,
)
from kora.models.errors import ApiErrorCode
from tests.cli.process import collect_cli, kora
from tests.client.support import (
    BOUND,
    CREDENTIAL,
    Reader,
    Writer,
    peer,
    read_request,
    reply,
)
from tests.support.observability import ProcessResult

RUN = "run_" + "1" * 26
VERSION = "gv_" + "2" * 26
ACCEPTED = json.dumps(
    {
        "outcome": "accepted",
        "status": "pending",
        "run_id": RUN,
        "graph_version_id": VERSION,
    }
).encode()
TRIGGER = ["trigger", "report", "--namespace", "team", "--wait"]


def event_page(kind: str) -> bytes:
    at = "2026-12-18T09:00:00.000000Z"
    event = {
        "at": at,
        "actor": {"kind": "system", "component": "scheduler"},
        "run_id": RUN,
        "node_instance_id": None,
        "attempt_id": None,
        "id": "event_" + "3" * 26,
        "kind": kind,
    }
    return json.dumps(
        {
            "graph": "report",
            "graph_version_id": VERSION,
            "graph_version_number": 1,
            "items": [event],
            "next_cursor": None,
            "observed_at": at,
        }
    ).encode()


def terminal_page(kind: str, reason: str, path: str) -> bytes:
    page = json.loads(event_page(kind))
    terminal = page["items"][0]
    terminal["reason"] = reason
    page["items"].append(
        {
            **terminal,
            "id": "event_" + "2" * 26,
            "kind": kind.replace("run.", "node."),
            "node_path": path,
        }
    )
    return json.dumps(page).encode()


@pytest.mark.asyncio
async def test_wait_stops_on_failure_cancellation_or_skip() -> None:
    requests: list[bytes] = []
    skip = b'{"outcome":"skipped","run_id":null,"reason":"overlap"}'
    conflict = definitive_error(ApiErrorCode.CONFLICT, request_id="req_saved")
    record = conflict.model_dump(mode="json")

    async def handle(reader: Reader, writer: Writer) -> None:
        path = (await read_request(reader)).split()[1].rsplit(b"/", 1)[1]
        requests.append(path)
        if path == b"runs":
            reply(writer, skip if kind == "skip" else ACCEPTED)
        elif path == b"events":
            reason = "cancelled" if kind == "run.cancelled" else "unknown_message_id"
            reply(writer, terminal_page(kind, reason, "rank"))
        else:
            reply(writer, error, b"HTTP/1.1 409 Conflict")

    async with peer(handle) as api:
        env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL}
        for kind in ("run.failed", "run.cancelled"):
            record["error"]["details"] = {
                "reason": kind.replace(".", "_"),
                "next_action": "check_runs_or_events",
            }
            error = json.dumps(record).encode()
            requests.clear()

            human = await kora(TRIGGER, env)
            machine = await kora(
                ["result", RUN, "--namespace", "team", "--wait", "--json"], env
            )

            assert requests == [b"runs", b"events", b"result", b"events", b"result"]
            assert human.code == machine.code == 1
            assert human.stdout == machine.stderr == b""
            assert f"kora events {RUN} --namespace team".encode() in human.stderr
            assert machine.stdout == error + b"\n"
            assert b"node_path: rank" in human.stderr
            expected = (
                b"cancelled" if kind == "run.cancelled" else b"unknown_message_id"
            )
            assert b"failure_reason: " + expected in human.stderr
        kind = "skip"
        requests.clear()

        skipped = await kora([*TRIGGER, "--json"], env)

    assert requests == [b"runs"]
    assert skipped.code == 0
    assert json.loads(skipped.stdout) == json.loads(skip)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reported", "final_attempt_reason", "expected_reason"),
    [
        (None, None, None),
        ("nonzero_exit", None, b"nonzero_exit"),
        (None, "harness_error", b"harness_error"),
    ],
)
async def test_wait_ignores_failed_attempt_from_recovered_node(
    reported: str | None,
    final_attempt_reason: str | None,
    expected_reason: bytes | None,
) -> None:
    page = json.loads(event_page("run.failed"))
    terminal = page["items"][0]
    rows: list[tuple[str, str, str | None, str | None, str | None]] = [
        ("node.failed", "final", None, "node_" + "2" * 26, "att_" + "2" * 26),
    ]
    if final_attempt_reason is not None:
        rows.append(
            (
                "attempt.failed",
                "final",
                final_attempt_reason,
                "node_" + "2" * 26,
                "att_" + "2" * 26,
            )
        )
    rows.extend(
        [
            ("node.succeeded", "earlier", None, "node_" + "1" * 26, "att_" + "3" * 26),
            (
                "attempt.failed",
                "earlier",
                "nonzero_exit",
                "node_" + "1" * 26,
                "att_" + "1" * 26,
            ),
        ]
    )
    for index, (kind, path, reason, node_id, attempt_id) in enumerate(rows):
        page["items"].append(
            {
                **terminal,
                "id": "event_" + str(5 - index) * 26,
                "kind": kind,
                "node_path": path,
                "reason": reason,
                "node_instance_id": node_id,
                "attempt_id": attempt_id,
            }
        )
    conflict = definitive_error(ApiErrorCode.CONFLICT, request_id="req_saved")
    record = conflict.model_dump(mode="json")
    details: dict[str, object] = {
        "reason": "run_failed",
        "next_action": "check_runs_or_events",
    }
    if reported is not None:
        details["failure_reason"] = reported
    record["error"]["details"] = details

    async def handle(reader: Reader, writer: Writer) -> None:
        if b"/events " in await read_request(reader):
            reply(writer, json.dumps(page).encode())
        else:
            reply(writer, json.dumps(record).encode(), b"HTTP/1.1 409 Conflict")

    async with peer(handle) as api:
        env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL}

        human = await kora(["result", RUN, "--namespace", "team", "--wait"], env)

    assert human.code == 1
    assert b"node_path: final" in human.stderr
    assert b"earlier" not in human.stderr
    if expected_reason is None:
        assert b"nonzero_exit" not in human.stderr
    else:
        assert b"failure_reason: " + expected_reason in human.stderr


@pytest.mark.asyncio
async def test_wait_prefers_reason_bearing_child_over_reasonless_parent() -> None:
    page = json.loads(event_page("run.failed"))
    terminal = page["items"][0]
    rows: list[tuple[str, str, str | None, str, str | None]] = [
        ("node.failed", "refine", None, "node_" + "2" * 26, None),
        (
            "node.failed",
            "refine@1.accept",
            "artifact_invalid",
            "node_" + "1" * 26,
            "att_" + "1" * 26,
        ),
    ]
    for index, (kind, path, reason, node_id, attempt_id) in enumerate(rows):
        page["items"].append(
            {
                **terminal,
                "id": "event_" + str(5 - index) * 26,
                "kind": kind,
                "node_path": path,
                "reason": reason,
                "node_instance_id": node_id,
                "attempt_id": attempt_id,
            }
        )
    conflict = definitive_error(ApiErrorCode.CONFLICT, request_id="req_saved")
    record = conflict.model_dump(mode="json")
    record["error"]["details"] = {
        "reason": "run_failed",
        "next_action": "check_runs_or_events",
    }

    async def handle(reader: Reader, writer: Writer) -> None:
        if b"/events " in await read_request(reader):
            reply(writer, json.dumps(page).encode())
        else:
            reply(writer, json.dumps(record).encode(), b"HTTP/1.1 409 Conflict")

    async with peer(handle) as api:
        env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL}

        human = await kora(["result", RUN, "--namespace", "team", "--wait"], env)

    assert human.code == 1
    assert b"failure_reason: artifact_invalid" in human.stderr
    assert b"node_path: refine@1.accept" in human.stderr


@pytest.mark.asyncio
async def test_wait_omits_node_with_conflicting_failure_reason() -> None:
    page = json.loads(event_page("run.failed"))
    terminal = page["items"][0]
    terminal["reason"] = "timeout"
    page["items"].append(
        {
            **terminal,
            "id": "event_" + "5" * 26,
            "kind": "node.failed",
            "node_path": "validate",
            "reason": "artifact_invalid",
            "node_instance_id": "node_" + "1" * 26,
            "attempt_id": "att_" + "1" * 26,
        }
    )
    conflict = definitive_error(ApiErrorCode.CONFLICT, request_id="req_saved")
    record = conflict.model_dump(mode="json")
    record["error"]["details"] = {
        "reason": "run_failed",
        "failure_reason": "timeout",
        "next_action": "check_runs_or_events",
    }

    async def handle(reader: Reader, writer: Writer) -> None:
        if b"/events " in await read_request(reader):
            reply(writer, json.dumps(page).encode())
        else:
            reply(writer, json.dumps(record).encode(), b"HTTP/1.1 409 Conflict")

    async with peer(handle) as api:
        env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL}

        human = await kora(["result", RUN, "--namespace", "team", "--wait"], env)

    assert human.code == 1
    assert b"failure_reason: timeout" in human.stderr
    assert b"node_path: validate" not in human.stderr
    assert b"artifact_invalid" not in human.stderr


async def interrupt_pending_cli(
    args: list[str], env: dict[str, str], pending: asyncio.Event
) -> ProcessResult:
    launched = asyncio.create_task(
        asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-m",
            "kora",
            *args,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    )
    child = await launched
    try:
        await asyncio.wait_for(pending.wait(), 15)
        child.send_signal(signal.SIGINT)
        return await collect_cli(launched, 15)
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


@pytest.mark.asyncio
async def test_wait_preserves_run_on_deadline_and_keyboard_interrupt() -> None:
    polling = asyncio.Event()
    args = [*TRIGGER, "--timeout", "1"]

    async def handle(reader: Reader, writer: Writer) -> None:
        request = await read_request(reader)
        if request.startswith(b"POST "):
            reply(writer, ACCEPTED)
        else:
            assert b"/events " in request
            polling.set()
            reply(writer, event_page("run.started"))

    async with peer(handle) as api:
        env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL}
        human, machine = await asyncio.gather(
            kora(args, env), kora([*args, "--json"], env)
        )
        polling.clear()
        interrupted = await interrupt_pending_cli(TRIGGER, env, polling)

    assert human.code == machine.code == 1
    assert human.stdout == machine.stderr == interrupted.stdout == b""
    assert interrupted.code == 130
    assert RUN.encode() in interrupted.stderr
    assert b"Traceback" not in interrupted.stderr
    assert f"kora events {RUN} --namespace team".encode() in human.stderr
    assert f"kora result {RUN} --namespace team".encode() in human.stderr
    error = json.loads(machine.stdout)["error"]
    assert error["code"] == "CLT002"
    assert error["details"] == {
        "reason": "wait_timeout",
        "run_id": RUN,
        "namespace": "team",
    }


@pytest.mark.asyncio
async def test_wait_preserves_observed_failure_when_result_stalls() -> None:
    args = ["result", RUN, "--namespace", "team", "--wait", "--timeout", "1"]
    requests: list[bytes] = []

    async def handle(reader: Reader, writer: Writer) -> None:
        path = (await read_request(reader)).split()[1].rsplit(b"/", 1)[1]
        requests.append(path)
        if path == b"events":
            reply(writer, terminal_page("run.failed", "cel_bound_exceeded", "decide"))
        else:
            assert await asyncio.wait_for(reader.read(), 10) == b""

    async with peer(handle) as api:
        env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL}

        human, machine = await asyncio.gather(
            kora(args, env), kora([*args, "--json"], env)
        )

    assert sorted(requests) == [b"events", b"events", b"result", b"result"]
    assert human.code == machine.code == 1
    assert human.stdout == machine.stderr == b""
    assert human.stderr.count(b"failure_reason: cel_bound_exceeded") == 1
    assert human.stderr.count(b"node_path: decide") == 1
    assert human.stderr.count(b"256 values") == 1
    assert b"Timed out" in human.stderr
    assert json.loads(machine.stdout)["error"]["code"] == "CLT002"


def test_invalid_values_refused_before_transport(
    capsys: pytest.CaptureFixture[str],
) -> None:
    schedule = [
        "schedule",
        "set",
        "report",
        "--graph-version",
        VERSION,
        "--timezone",
        "UTC",
    ]
    commands = [
        [*schedule, "--cron", "25:00"],
        [*schedule, "--cron", "@daily", "--misfire", "private"],
        ["run", "graph.py", "--timeout", "601"],
        ["trigger", "report", "--timeout", "120"],
        ["result", RUN, "--timeout", "1"],
        *[
            [*TRIGGER, "--timeout", value]
            for value in ("0", "-1", "nan", "inf", "private")
        ],
        *[
            ["result", RUN, "--wait", "--timeout", value]
            for value in ("0.9", "600.1", "-inf")
        ],
    ]
    results: list[tuple[int, str, str]] = []

    for command in commands:
        code = main([*command, "--json"], {})
        out, err = capsys.readouterr()
        results.append((code, out, err))

    for index, (code, out, err) in enumerate(results):
        assert (code, err) == (2, "")
        error = json.loads(out)["error"]
        assert error["code"] == "API003"
        assert "private" not in out
        assert "25:00" not in out
        if index < 2:
            assert error["details"]["field_path"] == ("cron", "misfire")[index]
        else:
            assert "--timeout" in error["message"]


@pytest.mark.asyncio
async def test_run_pins_deployed_documents_and_honors_explicit_credentials(
    tmp_path: Path,
) -> None:
    graph = {"namespace": "team", "id": "report", "params": {"type": "object"}}
    document = json.dumps({"graph": graph}, separators=(",", ":")).encode()
    compiled = tmp_path / "graph.json"
    compiled.write_bytes(document)
    canonical = json.dumps(
        {"graph": graph}, sort_keys=True, separators=(",", ":")
    ).encode()
    yaml = tmp_path / "graph.yaml"
    yaml.write_text("graph: {namespace: team, id: report, params: {type: object}}\n")
    deployed = json.dumps(
        {
            "graph_version_id": VERSION,
            "number": 1,
            "ir_digest": hashlib.sha256(canonical).hexdigest(),
            "execution_contract_digest": "e" * 64,
            "deployment_digest": "d" * 64,
            "reused": True,
            "warnings": [],
        }
    ).encode()
    skipped = b'{"outcome":"skipped","run_id":null,"reason":"overlap"}'
    requests: list[bytes] = []
    options = [
        "--param",
        "count=2",
        "--idempotency-key",
        "start-1",
        "--allow-unenforced-secrets",
        "--json",
    ]

    async def handle(reader: Reader, writer: Writer) -> None:
        raw = await read_request(reader)
        requests.append(raw)
        reply(writer, deployed if b"/versions " in raw else skipped)

    async with peer(handle) as api:
        env = {
            "KORA_URL": api.url,
            "KORA_TOKEN": CREDENTIAL,
            "KORA_STATE_DIR": str(tmp_path / "absent"),
        }

        mismatch = await kora(
            ["run", str(compiled), "--namespace", "other", *options], env
        )
        results = [
            await kora(["run", str(path), *options], env) for path in (compiled, yaml)
        ]

    assert mismatch.code == 2
    assert json.loads(mismatch.stdout)["error"]["code"] == "API003"
    assert len(requests) == 4
    for index, result in enumerate(results):
        assert result.code == 0
        assert json.loads(result.stdout) == json.loads(skipped)
        deploy, trigger = requests[2 * index : 2 * index + 2]
        assert deploy.startswith(
            b"POST /api/v1/namespaces/team/graphs/report/versions "
        )
        assert trigger.startswith(b"POST /api/v1/namespaces/team/graphs/report/runs ")
        assert b"idempotency-key: start-1\r\n" in trigger.lower()
        assert json.loads(trigger.partition(b"\r\n\r\n")[2]) == {
            "params": {"count": 2},
            "graph_version": VERSION,
            "allow_unenforced_secrets": True,
        }


@pytest.mark.asyncio
async def test_accepted_wait_errors_retain_read_targets_and_direct_results() -> None:
    forbidden = definitive_error(ApiErrorCode.FORBIDDEN, request_id="req_read")
    refusal = forbidden.model_dump_json().encode()
    args = ["result", RUN, "--namespace", "team", "--wait", "--json"]

    async def handle(reader: Reader, writer: Writer) -> None:
        request = await read_request(reader)
        if request.startswith(b"POST "):
            reply(writer, ACCEPTED)
        elif b"/events " in request:
            reply(writer, event_page("run.succeeded") if code == "API005" else b"{}")
        else:
            reply(writer, refusal, b"HTTP/1.1 403 Forbidden")
        await writer.drain()
        assert await asyncio.wait_for(reader.read(1), BOUND) == b""

    async with peer(handle) as api:
        env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL}

        for code in ("API005", "CLT003"):
            human = await kora(TRIGGER, env)
            machine = await kora([*TRIGGER, "--json"], env)
            direct = await kora(args, env)

            assert human.code == machine.code == direct.code == 1
            assert human.stdout == machine.stderr == direct.stderr == b""
            assert b"may already" not in human.stderr
            assert b"was accepted" in human.stderr
            error = json.loads(machine.stdout)["error"]
            assert error["code"] == code
            assert error["details"]["run_id"] == RUN
            assert error["details"]["namespace"] == "team"
            for operation in ("events", "result"):
                read = f"kora {operation} {RUN} --namespace team"
                assert read in error["details"]["recovery_hint"]
                assert read.encode() in human.stderr
            if code == "API005":
                assert error["request_id"] == "req_read"
                assert direct.stdout == refusal + b"\n"
            else:
                assert error["details"]["outcome"] == "accepted"
                assert "run_id" not in json.loads(direct.stdout)["error"]["details"]


def published_report(graph: Path) -> bytes:
    document = b'{"graph":{"namespace":"team","id":"report"}}'
    graph.write_bytes(document)
    canonical = b'{"graph":{"id":"report","namespace":"team"}}'
    return json.dumps(
        {
            "graph_version_id": VERSION,
            "number": 2,
            "ir_digest": hashlib.sha256(canonical).hexdigest(),
            "execution_contract_digest": "e" * 64,
            "deployment_digest": "d" * 64,
            "reused": False,
            "warnings": [],
        }
    ).encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["trigger", "run"])
async def test_json_interrupt_returns_only_a_confirmed_receipt(
    tmp_path: Path, command: str
) -> None:
    graph = tmp_path / "report.json"
    deployment = published_report(graph)
    target = str(graph) if command == "run" else "report"
    args = [command, target, "--json", "--idempotency-key", "private-key"]
    if command == "trigger":
        args.append("--wait")
    blocked = asyncio.Event()
    requests: list[bytes] = []
    accepted = json.loads(ACCEPTED)
    response = json.dumps({**accepted, "extra": "private-value"}).encode()

    async def handle(reader: Reader, writer: Writer) -> None:
        request = await read_request(reader)
        operation = request.split()[1].rsplit(b"/", 1)[1]
        requests.append(operation)
        if operation == b"versions":
            reply(writer, deployment, b"HTTP/1.1 201 Created")
        elif operation == b"runs" and confirmed:
            reply(writer, response, b"HTTP/1.1 201 Created")
        else:
            blocked.set()
            assert await asyncio.wait_for(reader.read(), 10) == b""

    async with peer(handle) as api:
        env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL, "KORA_NAMESPACE": "team"}

        confirmed = False
        uncertain = await interrupt_pending_cli(args, env, blocked)
        blocked.clear()
        confirmed = True
        interrupted = await interrupt_pending_cli(args, env, blocked)

    start = [b"versions", b"runs"] if command == "run" else [b"runs"]
    assert requests == [*start, *start, b"events"]
    assert uncertain.code == interrupted.code == 130
    assert uncertain.stdout == uncertain.stderr == b""
    assert json.loads(interrupted.stdout) == accepted
    assert f"kora result {RUN} --namespace team --wait".encode() in interrupted.stderr
    for marker in (b"private-key", b"private-value", CREDENTIAL.encode(), b"Traceback"):
        assert marker not in interrupted.stdout + interrupted.stderr


@pytest.mark.asyncio
async def test_interrupt_after_publish_discloses_default_and_uncertain_start(
    tmp_path: Path,
) -> None:
    graph = tmp_path / "report.json"
    deployment = published_report(graph)
    pending = asyncio.Event()
    requests: list[bytes] = []
    args = [
        "run",
        str(graph),
        "--namespace",
        "team",
        "--idempotency-key",
        "private-key",
    ]

    async def handle(reader: Reader, writer: Writer) -> None:
        request = await read_request(reader)
        requests.append(request.split()[1].rsplit(b"/", 1)[1])
        if requests[-1] == b"versions":
            reply(writer, deployment, b"HTTP/1.1 201 Created")
        else:
            pending.set()
            assert await asyncio.wait_for(reader.read(), 10) == b""

    async with peer(handle) as api:
        env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL}

        result = await interrupt_pending_cli(args, env, pending)

    assert requests == [b"versions", b"runs"]
    assert result.code == 130
    assert result.stdout == b""
    message = result.stderr.decode()
    assert (
        f"Published graph version {VERSION} (number 2) and made it the default"
        in message
    )
    assert "kora launchable-graphs report --namespace team" in message
    assert (
        "kora set-default report --graph-version gv_PREVIOUS "
        f"--expected-graph-version {VERSION} --namespace team" in message
    )
    assert "acceptance is unknown" in message
    assert "--idempotency-key" in message
    assert "private-key" not in message
    assert "Traceback" not in message


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["deploy", "run"])
async def test_busy_deployment_retries_only_the_same_version_request(
    tmp_path: Path, command: str
) -> None:
    graph = tmp_path / "report.json"
    deployment = published_report(graph)
    busy = (
        dependency_unavailable(
            DependencyRetryContext.PROVEN_PRE_EFFECT, request_id="req_busy"
        )
        .model_dump_json()
        .encode()
    )
    requests: list[bytes] = []
    bodies: list[bytes] = []

    async def handle(reader: Reader, writer: Writer) -> None:
        raw = await read_request(reader)
        action = raw.split()[1].rsplit(b"/", 1)[1]
        requests.append(action)
        if action == b"versions":
            bodies.append(raw.partition(b"\r\n\r\n")[2])
            if not exhausted and len(requests) == 2:
                reply(writer, deployment, b"HTTP/1.1 201 Created")
                return
        reply(writer, busy, b"HTTP/1.1 503 Service Unavailable")

    async with peer(handle) as api:
        env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL}
        args = [command, str(graph)]
        exhausted = False

        result = await kora(args, env)
        first = requests.copy()
        requests.clear()
        exhausted = True
        failure = await kora(args, env)
        machine = await kora([*args, "--json"], env)

    if command == "deploy":
        assert first == [b"versions"] * 2
        assert result.code == 0
        assert result.stderr == b""
        assert VERSION.encode() in result.stdout
    else:
        assert first == [b"versions", b"versions", b"runs"]
        assert result.code == 1
        assert result.stdout == b""
        assert b"failed during start" in result.stderr
        assert b"same --idempotency-key" in result.stderr
        assert b"made it the default" in result.stderr
    assert requests == [b"versions"] * 8
    assert len(set(bodies)) == 1
    assert failure.code == machine.code == 1
    assert failure.stdout == machine.stderr == b""
    assert b"failed during deploy" in failure.stderr
    assert b"failed during start" not in failure.stderr
    assert machine.stdout == busy + b"\n"
