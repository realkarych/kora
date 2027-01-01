import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from kora.__main__ import main
from kora.api.errors import definitive_error
from kora.cli.output import safe_text
from kora.cli.parameters import run_parameter_issue, trigger_parameters
from kora.ir.json import JsonObject
from kora.ir.parameter_issue import ParameterIssue, ParameterRule
from kora.models.errors import ApiError, ApiErrorCode, ApiErrorEnvelope, EmptyDetails
from tests.cli.process import kora
from tests.client.support import CREDENTIAL, Reader, Writer, peer, read_request, reply
from tests.engine.approval_cost_support import coverage
from tests.ir.test_cost_models import NOW, TOKENS, model_payload, run_payload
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
        env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL}
        if "--namespace" not in command:
            env["KORA_NAMESPACE"] = "default"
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
    limited, _ = await cli_outputs(
        ["events", RUN, "--limit", "5"], json.dumps(page).encode()
    )
    scoped, _ = await cli_outputs(
        ["events", RUN, "--namespace", "team", "--limit", "5"],
        json.dumps(page).encode(),
    )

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
    assert limited.stdout.decode().endswith(
        f"Continue with kora events {RUN} --limit 5 --cursor more\n"
    )
    assert scoped.code == 0
    assert scoped.stdout.decode().endswith(
        f"Continue with kora events {RUN} --namespace team --limit 5 --cursor more\n"
    )


@pytest.mark.asyncio
async def test_api_hints_are_command_specific_and_only_on_human_stderr() -> None:
    cases: list[tuple[list[str], ApiErrorCode, bytes, bytes]] = [
        (
            ["result", RUN],
            ApiErrorCode.NOT_FOUND,
            b"HTTP/1.1 404 Not Found",
            b"Check the run status with kora runs or kora events. "
            b"Saved results require a successful run and transcript access.\n",
        ),
        (
            ["result", RUN],
            ApiErrorCode.UNAVAILABLE,
            b"HTTP/1.1 503 Service Unavailable",
            b"Result unavailable. Retry this read. If it persists, check stored "
            b"artifacts and any changed command profiles.\n",
        ),
        (
            SET_DEFAULT,
            ApiErrorCode.CONFLICT,
            b"HTTP/1.1 409 Conflict",
            b"Check the current default with kora launchable-graphs "
            b"feedback before retrying.\n",
        ),
        (
            [*SET_DEFAULT, "--namespace", "team"],
            ApiErrorCode.CONFLICT,
            b"HTTP/1.1 409 Conflict",
            b"Check the current default with kora launchable-graphs "
            b"feedback --namespace team before retrying.\n",
        ),
        (
            ["cancel", RUN, "--preview"],
            ApiErrorCode.APPROVAL_STALE,
            b"HTTP/1.1 409 Conflict",
            b"The preview is stale or the run is not cancellable. "
            + f"Preview the run again with kora cancel {RUN} --preview.\n".encode(),
        ),
        (
            ["cancel", RUN, "--namespace", "team", "--revision", "a" * 64],
            ApiErrorCode.APPROVAL_STALE,
            b"HTTP/1.1 409 Conflict",
            (
                "The preview is stale or the run is not cancellable. "
                f"Preview the run again with kora cancel {RUN} --preview "
                "--namespace team.\n"
            ).encode(),
        ),
        (
            [
                "runs",
                "resolve",
                RUN,
                "--namespace",
                "team",
                "--fail",
                "--revision",
                "a" * 64,
            ],
            ApiErrorCode.APPROVAL_STALE,
            b"HTTP/1.1 409 Conflict",
            (
                f"Review kora events {RUN} --namespace team "
                "for attempt.recovery_required. Verify process exit and any "
                "external effects. "
                f"Check the revision with kora cancel {RUN} --preview "
                "--namespace team.\n"
            ).encode(),
        ),
        (
            ["inbox"],
            ApiErrorCode.NOT_FOUND,
            b"HTTP/1.1 404 Not Found",
            b"Inbox requires a team installation "
            b"(and commit-bound review routes for bound-inbox).\n",
        ),
        (SET_DEFAULT, ApiErrorCode.NOT_FOUND, b"HTTP/1.1 404 Not Found", b""),
        (["result", RUN], ApiErrorCode.CONFLICT, b"HTTP/1.1 409 Conflict", b""),
    ]
    for command in (
        ["session", "--cursor", "private/value"],
        ["events", RUN, "--limit", "0"],
        ["artifacts", RUN, "--cursor", "private/value"],
        ["actions", RUN, "--limit", "0"],
        ["lineage", "art_" + "1" * 26, "--direction", "upstream", "--limit", "0"],
        ["launchable-graphs", "--cursor", "private/value"],
    ):
        cases.append((command, ApiErrorCode.VALIDATION, b"HTTP/1.1 422 Invalid", b""))

    for command, code, status, hint in cases:
        error = (
            ApiErrorEnvelope(
                error=ApiError(
                    code=code,
                    message="Required service is unavailable.",
                    retryable=True,
                    details=EmptyDetails(),
                    request_id="req_saved",
                )
            )
            if code is ApiErrorCode.UNAVAILABLE
            else definitive_error(code, request_id="req_saved")
        )
        body = error.model_dump_json(indent=2).encode()

        human, machine = await cli_outputs(command, body, status)

        assert human.code == machine.code == 1
        assert human.stdout == b""
        assert machine.stdout == body + b"\n"
        assert human.stderr == f"kora: {code}: {error.error.message}\n".encode() + hint
        assert machine.stderr == b""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "phrases"),
    [
        (
            [],
            [
                "KORA_PERSONAL_CODEX",
                "working directory",
                "Check a graph before deployment.",
            ],
        ),
        (["preflight"], ["without publishing it or starting a run"]),
        (["deploy"], ["without external command files"]),
        (["demo"], ["recovers the same run by default", "new key for a fresh demo"]),
        (
            ["api"],
            [
                "KORA_PERSONAL_CODEX",
                "process group leader",
                "PID = PGID",
                "working directory",
                "personal HTTPS console",
                "fixed, nonzero --port matching KORA_API_HTTPS_ORIGIN",
            ],
        ),
        (["doctor"], ["--state-root", "personal API"]),
        (["schedule"], ["--param KEY=JSON", "keeps it paused", "gv_..."]),
        (["cancel"], ["private", "public events"]),
        (["mcp"], ["KORA_MCP_TOKEN", "kora_session"]),
        (["inputs"], ["16 KiB", "32 levels", "local copy"]),
        (
            ["trigger"],
            [
                "API003",
                "--idempotency-key",
                "Optional. Omit for a new run.",
                "reuse the same key and inputs",
                "original pending receipt",
                "kora runs or kora events",
            ],
        ),
        (
            ["webhook", "set"],
            [
                "WEBHOOK_<binding_id>",
                "mode 0600",
                "KORA_API_WEBHOOK_SECRETS",
                "personal HTTPS console",
                "fixed, nonzero --port matching KORA_API_HTTPS_ORIGIN",
                "trigger_name",
                "1-64 lowercase ASCII letters",
                "starting with a letter",
                "only if absent",
            ],
        ),
        (["experiment"], ["recorded team installation", "KORA_URL", "KORA_TOKEN"]),
        (["runs"], ["Supply each filter only once"]),
        (["up"], ["KORA_REPOSITORIES", "folder with spaces", "JSON key"]),
        (["result"], ["kora events", "kora-ID.patch", "KORA_WORKTREES_DIR"]),
        (["artifacts"], ["kora events", "kora-ID.patch", "KORA_WORKTREES_DIR"]),
        (
            ["run"],
            [
                "--idempotency-key",
                "Optional. Omit for a new run.",
                "reuse the same key and inputs",
                "Repeat for each input",
                "kora-ID.patch",
                "KORA_WORKTREES_DIR",
            ],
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
    if not command:
        assert "..." not in help_text.split("Commands:")[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "phrase", "steps"),
    [
        ("run_in_progress", "still in progress", ("events", "result")),
        ("run_failed", "Run failed", ("events", "artifacts", "inputs")),
        ("run_cancelled", "was cancelled", ("events",)),
    ],
)
async def test_result_conflicts_offer_status_specific_next_steps(
    reason: str, phrase: str, steps: tuple[str, ...]
) -> None:
    error = definitive_error(ApiErrorCode.CONFLICT, request_id="req_saved")
    record = error.model_dump(mode="json")
    record["error"]["retryable"] = reason == "run_in_progress"
    record["error"]["details"] = {
        "reason": reason,
        "next_action": "check_runs_or_events",
    }
    body = json.dumps(record).encode()

    human, machine = await cli_outputs(["result", RUN], body, b"HTTP/1.1 409 Conflict")

    assert human.code == machine.code == 1
    assert machine.stdout == body + b"\n"
    assert human.stdout == machine.stderr == b""
    message = human.stderr.decode()
    assert "API002" in message
    assert phrase in message
    assert f"reason: {reason}" in message
    assert "next_action: check_runs_or_events" in message
    assert all(f"kora {step} {RUN}" in message for step in steps)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["artifact_invalid", "private-content"])
async def test_human_result_shows_only_known_failure_reasons(reason: str) -> None:
    error = definitive_error(ApiErrorCode.CONFLICT, request_id="req_saved")
    record = error.model_dump(mode="json")
    record["error"]["details"] = {
        "reason": "run_failed",
        "failure_reason": reason,
        "next_action": "check_runs_or_events",
        "future_field": True,
    }
    body = json.dumps(record).encode()

    human, machine = await cli_outputs(["result", RUN], body, b"HTTP/1.1 409 Conflict")

    assert human.code == machine.code == 1
    assert human.stdout == machine.stderr == b""
    assert b"private-content" not in human.stderr + machine.stdout
    if reason == "artifact_invalid":
        assert machine.stdout == body + b"\n"
        assert b"failure_reason: artifact_invalid" in human.stderr
    else:
        assert b"CLT003" in human.stderr
        assert json.loads(machine.stdout)["error"]["code"] == "CLT003"
        assert b"failure_reason:" not in human.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("config_error", b"Configuration or client authentication failed."),
        (
            "harness_error",
            b"The agent client could not start, failed, or refused the turn.",
        ),
    ],
)
async def test_human_result_explains_config_and_harness_failures(
    reason: str, expected: bytes
) -> None:
    error = definitive_error(ApiErrorCode.CONFLICT, request_id="req_saved")
    record = error.model_dump(mode="json")
    record["error"]["details"] = {
        "reason": "run_failed",
        "failure_reason": reason,
        "next_action": "check_runs_or_events",
    }
    body = json.dumps(record).encode()

    human, machine = await cli_outputs(["result", RUN], body, b"HTTP/1.1 409 Conflict")

    assert human.code == machine.code == 1
    assert human.stdout == machine.stderr == b""
    assert machine.stdout == body + b"\n"
    assert f"failure_reason: {reason}".encode() in human.stderr
    assert expected in human.stderr
    assert b"claude auth status" not in human.stderr


def test_run_parameters_follow_only_referenced_type_contracts() -> None:
    ir: JsonObject = {
        "graph": {
            "params": {
                "type": "object",
                "properties": {"issue": {"$ref": "urn:kora:artifact:Issue"}},
            }
        },
        "type_contracts": {
            "Issue": {"schema": {"$ref": "urn:kora:artifact:Issue:Id"}},
            "Issue/Id": {"schema": {"type": "string", "minLength": 2}},
            "Unused": {"schema": {"$ref": "urn:kora:artifact:Unused"}},
        },
    }

    valid = run_parameter_issue(ir, {"issue": "id"})
    invalid = run_parameter_issue(ir, {"issue": "x"})
    absent = run_parameter_issue({"graph": {}}, {"private": "payload"})

    assert valid is None
    assert invalid == ParameterIssue(
        "params.issue", ParameterRule.MIN_LENGTH, "length >= 2"
    )
    assert absent is not None
    assert absent.field_path == "params"
    assert absent.rule == ParameterRule.ADDITIONAL_PROPERTIES


@pytest.mark.asyncio
async def test_human_parameter_error_escapes_untrusted_text() -> None:
    error = definitive_error(ApiErrorCode.VALIDATION, request_id="req_saved")
    record = error.model_dump(mode="json")
    record["error"]["details"] = {
        "field_path": "params.items",
        "rule": "type",
        "expected": "array\x1b[31m\u202e",
        "errors": [
            None,
            {"code": 1, "message": "hidden"},
            *[{"code": "IR001", "message": f"error {index}"} for index in range(9)],
        ],
        "private": "payload marker",
    }
    body = json.dumps(record).encode()
    version = "gv_" + "1" * 26
    command = ["trigger", "report", "--namespace", "team", "--graph-version", version]

    human, machine = await cli_outputs(command, body, b"HTTP/1.1 422 Invalid")
    escaped = safe_text("\ud800\udcff\udfff")

    assert escaped == r"\ud800\udcff\udfff"
    assert human.stdout == machine.stderr == b""
    assert machine.stdout == body + b"\n"
    assert b"field_path: params.items" in human.stderr
    assert b"rule: type" in human.stderr
    assert rb"expected: array\u001b[31m\u202e" in human.stderr
    assert [line.strip() for line in human.stderr.splitlines() if b"IR001" in line] == [
        f"IR001: error {index}".encode() for index in range(8)
    ]
    assert b"hidden" not in human.stderr
    assert b"payload marker" not in human.stderr
    assert (
        "the parameter schema with kora launchable-graphs report "
        f"--namespace team --graph-version {version}"
    ) in human.stderr.decode()
    assert b"same --idempotency-key" in human.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["inputs", "result"])
async def test_human_content_keeps_unicode_and_escapes_controls(command: str) -> None:
    text = "Привет 😭🛒\x00\x1b\x7f\x9b\u2028\u2029\u202e\u2067"
    content = {"text": text}
    document: dict[str, object] = {"run_id": RUN, "graph_version_id": "gv_" + "2" * 26}
    if command == "inputs":
        document.update(
            graph="report", graph_version_number=1, truncated=False, params=content
        )
    else:
        document.update(
            node_path="report",
            attempt_id="att_" + "3" * 26,
            status="succeeded",
            output=content,
            usage=[],
            usage_coverage=coverage().model_dump(mode="json"),
        )

    human, machine = await cli_outputs([command, RUN], json.dumps(document).encode())

    assert human.code == machine.code == 0
    assert json.loads(machine.stdout) == document
    assert json.loads(human.stdout) == content
    assert "Привет 😭🛒" in human.stdout.decode()
    assert all(control not in human.stdout.decode() for control in text[-8:])
    assert human.stderr == machine.stderr == b""


@pytest.mark.asyncio
async def test_follow_refused_before_client_setup() -> None:
    command = ["events", RUN, "--follow"]

    human = await kora(command, {})
    machine = await kora([*command, "--json"], {})

    assert human.code == machine.code == 1
    assert b"--follow is not supported" in human.stderr
    assert b"kora events <run_id>" in human.stderr
    assert json.loads(machine.stdout)["error"]["code"] == "API003"
    assert json.loads(machine.stdout)["error"]["details"] == {
        "field_path": "follow",
        "rule": "unsupported_option",
        "expected": "omit follow",
    }
    assert human.stdout == machine.stderr == b""


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned", [True, False])
async def test_launch_suggestion_includes_required_inputs_and_version(
    pinned: bool,
) -> None:
    version = "gv_" + "3" * 26
    document = {
        "graph": "report",
        "number": 2,
        "graph_version_id": version,
        "params_schema": {"required": ["items", "request"]},
    }
    command = ["launchable-graphs", "report"]
    if pinned:
        command.extend(["--graph-version", version])

    human, machine = await cli_outputs(command, json.dumps(document).encode())

    assert human.code == machine.code == 0
    assert json.loads(machine.stdout) == document
    assert (
        f"kora trigger report --namespace default --graph-version {version} "
        "--param 'items=<JSON>' --param 'request=<JSON>'"
    ) in human.stdout.decode()
    assert b"Replace <JSON> inside the quotes" in human.stdout
    assert rb"write apostrophes as \u0027" in human.stdout
    assert b'--param "KEY=$(cat value.json)"' in human.stdout


def test_zsh_preserves_apostrophes_in_trigger_parameters(tmp_path: Path) -> None:
    shell = "/bin/zsh" if sys.platform == "darwin" else shutil.which("zsh") or "/bin/sh"
    messages = ["J'ai", "'VIP'"]
    (tmp_path / "value.json").write_text(json.dumps(messages), encoding="utf-8")
    script = (
        r"""printf '%s\n' --param 'inline=["J\u0027ai","\u0027VIP\u0027"]' """
        '--param "file=$(cat value.json)"'
    )

    process = subprocess.run(
        [shell, "-f", "-c", script],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        timeout=10,
    )
    flags = process.stdout.decode().splitlines()
    params = trigger_parameters(tuple(flags[1::2]))

    assert flags[::2] == ["--param", "--param"]
    assert params == {"inline": messages, "file": messages}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "option",
    ["--cron", "--misfire", "--misfire-grace", "--timezone", "--graph-version"],
)
async def test_schedule_invalid_flag_without_value_disclosure(option: str) -> None:
    fields = {
        "--cron": "0 8 * * FRI",
        "--misfire": "skip",
        "--misfire-grace": "300",
        "--timezone": "UTC",
        "--graph-version": "gv_" + "2" * 26,
    }
    fields[option] = "private-value"
    arguments = ["schedule", "set", "report", "--namespace", "default"]
    arguments.extend(part for pair in fields.items() for part in pair)
    field = option.removeprefix("--").replace("-", "_")
    if field == "misfire_grace":
        field = "misfire_grace_seconds"

    result = await kora(arguments, {})
    machine = await kora([*arguments, "--json"], {})

    assert result.code == 2
    assert f"invalid {option}" in result.stderr.decode()
    assert b"private-value" not in result.stderr
    assert (machine.code, machine.stderr) == (2, b"")
    assert b"private-value" not in machine.stdout
    error = json.loads(machine.stdout)["error"]
    assert error["code"] == "API003"
    assert error["details"]["field_path"] == field
    assert error["details"]["rule"] == f"invalid_{field}"
    assert error["details"]["expected"]


@pytest.mark.asyncio
async def test_lineage_usage_names_direction_inline() -> None:
    command = ["lineage", "art_" + "2" * 26]

    missing = await kora(command, {})
    help_text = await kora([*command, "--help"], {})

    assert missing.code == 2
    assert (
        b"Missing option '--direction'. Choose from: upstream, downstream"
        in missing.stderr
    )
    assert (
        b"--direction DIRECTION  upstream or downstream  [required]" in help_text.stdout
    )


@pytest.mark.asyncio
async def test_unsettled_cost_distinguishes_unstarted_attempts_from_subtotals() -> None:
    document = cost_document(run_payload(), "created", unsettled=True)
    body = json.dumps(document, default=str).encode()
    empty = json.dumps({**document, "nodes": []}, default=str).encode()
    cost = run_payload(models=[model_payload()], observed_at=NOW)
    running = cost_document(cost, "running", unsettled=True)
    running_body = json.dumps(running, default=str).encode()
    cancelled = cost_document(run_payload(), "cancelled", unsettled=False)
    cancelled["token_totals"] = document["token_totals"]
    settled = json.dumps(cancelled, default=str).encode()

    pending, ledger = await cli_outputs(["cost", RUN], empty)
    human, machine = await cli_outputs(["cost", RUN], body)
    subtotal, raw = await cli_outputs(["cost", RUN], running_body)
    final, saved = await cli_outputs(["cost", RUN], settled)

    assert pending.code == ledger.code == 0
    assert pending.stdout.startswith(b"No attempts recorded.")
    assert pending.stdout.index(b"interim") < pending.stdout.index(b"estimated USD 0")
    assert json.loads(ledger.stdout) == json.loads(empty)
    assert human.code == machine.code == 0
    assert json.loads(machine.stdout) == json.loads(body)
    assert b"No attempts have started yet" in human.stdout
    assert b"cost not yet recorded" in human.stdout
    assert b"USD 0" not in human.stdout
    assert b"\n  Step classify" in human.stdout
    assert b"\n    classify #1 created, unsettled" in human.stdout
    assert subtotal.code == raw.code == 0
    assert json.loads(raw.stdout) == json.loads(running_body)
    assert subtotal.stdout.count(b"(in progress; unsettled)") == 3
    assert final.code == saved.code == 0
    assert json.loads(saved.stdout) == json.loads(settled)
    assert b"estimated USD 0, complete coverage" in final.stdout
    assert b"interim" not in final.stdout


@pytest.mark.asyncio
async def test_claimed_attempt_without_usage_does_not_rule_out_execution() -> None:
    document = cost_document(run_payload(), "claimed", unsettled=True)
    body = json.dumps(document, default=str).encode()

    human, machine = await cli_outputs(["cost", RUN], body)

    assert human.code == machine.code == 0
    assert b"Run total  Cost not yet recorded" in human.stdout
    assert b"classify #1 claimed, unsettled" in human.stdout
    assert b"No attempts have started" not in human.stdout
    assert b"USD 0" not in human.stdout
    assert json.loads(machine.stdout) == json.loads(body)


@pytest.mark.asyncio
async def test_subscription_cost_explains_partial_coverage_and_observation() -> None:
    pricing: dict[str, object] = {
        "pricing_status": "not_billable",
        "completeness": "partial",
        "usd_estimate": None,
        "known_usd_estimate": None,
    }
    row = model_payload(**pricing, billing_classes=["subscription"], input_tokens=2)
    cost = run_payload(**pricing, models=[row], observed_at=NOW)
    document = cost_document(cost, "succeeded", unsettled=False)
    body = json.dumps(document, default=str).encode()

    human, machine = await cli_outputs(["cost", RUN], body)

    assert human.code == machine.code == 0
    assert json.loads(machine.stdout) == json.loads(body)
    assert (
        "partial (subscription — tokens recorded, no USD estimate)"
        in human.stdout.decode()
    )
    assert b"Observed (oldest):" in human.stdout
    assert b"in progress" not in human.stdout


def cost_document(
    cost: dict[str, object], status: str, *, unsettled: bool
) -> dict[str, object]:
    totals: dict[str, object] = dict.fromkeys(TOKENS, 0)
    totals.update(unknown_token_fields=[], input_tokens=0 if unsettled else 2)
    attempt = {
        "node_instance_id": "node_" + "2" * 26,
        "node_path": "classify",
        "attempt_id": "att_" + "3" * 26,
        "number": 1,
        "status": status,
        "cancel_cause": None,
        "unsettled": unsettled,
        "cost": cost,
    }
    return {
        "run_id": RUN,
        "cost": cost,
        "token_totals": totals,
        "nodes": [{"node_path": "classify", "cost": cost, "attempts": [attempt]}],
    }


@pytest.mark.asyncio
async def test_cancellation_guidance_distinguishes_finished_and_waiting_runs() -> None:
    page: dict[str, object] = {
        "run_id": RUN,
        "run_status": "succeeded",
        "cancellable": False,
        "revision": "a" * 64,
        "affected_nodes": 0,
        "affected_attempts": 0,
        "outstanding_attempts": 0,
        "offset": 0,
        "node_ids": [],
        "attempt_ids": [],
        "next_cursor": None,
    }

    command = ["cancel", RUN, "--namespace", "team"]
    preview = [*command, "--preview"]
    waiting = {**page, "run_status": "running"}
    error = definitive_error(ApiErrorCode.APPROVAL_STALE, request_id="req_saved")
    record = error.model_dump(mode="json")
    record["error"]["message"] = "Preview the run again before cancelling."
    refusal = json.dumps(record, indent=2).encode()
    receipt = {"run_id": RUN, "status": "cancelled", "outstanding_attempts": 0}

    async def apply(status: str, *flags: str) -> ProcessResult:
        body = json.dumps({**page, "run_status": status}).encode()

        async def handle(reader: Reader, writer: Writer) -> None:
            request = await read_request(reader)
            if request.startswith(b"GET "):
                reply(writer, body)
            elif status == "cancelled":
                reply(writer, json.dumps(receipt).encode())
            else:
                reply(writer, refusal, b"HTTP/1.1 409 Conflict")

        async with peer(handle) as api:
            env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL}
            return await kora([*command, *flags], env)

    human, machine = await cli_outputs(preview, json.dumps(page).encode())
    paused, raw = await cli_outputs(preview, json.dumps(waiting).encode())
    succeeded = await apply("succeeded")
    failed = await apply("failed")
    deferred = await apply("running")
    rejected = await apply("failed", "--json")
    replay = await apply("cancelled", "--json")

    assert human.code == machine.code == 0
    assert b"has finished and can no longer be cancelled" in human.stdout
    assert b"preview" not in human.stdout.lower()
    assert json.loads(machine.stdout) == page
    assert paused.code == raw.code == 0
    assert b"Wait" in paused.stdout
    assert f"kora cancel {RUN} --preview --namespace team" in paused.stdout.decode()
    assert json.loads(raw.stdout) == waiting
    assert deferred.code == 1
    assert deferred.stderr == b"kora: API006: " + paused.stdout.splitlines(True)[-1]
    for result in (succeeded, failed):
        assert result.code == 1
        assert result.stdout == b""
        assert result.stderr == (
            b"kora: API006: This run has finished and can no longer be cancelled.\n"
        )
    assert rejected.code == 1
    assert rejected.stdout == refusal + b"\n"
    assert rejected.stderr == b""
    assert replay.code == 0
    assert json.loads(replay.stdout) == receipt


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "noun"), [(1, "attempt"), (2, "attempts")])
async def test_cancel_receipt_agrees_with_outstanding_count(
    count: int, noun: str
) -> None:
    document = {
        "run_id": RUN,
        "status": "cancellation_requested",
        "outstanding_attempts": count,
    }
    command = ["cancel", RUN, "--revision", "a" * 64]

    human, machine = await cli_outputs(command, json.dumps(document).encode())

    assert human.code == machine.code == 0
    assert json.loads(machine.stdout) == document
    assert f"({count} outstanding {noun})" in human.stdout.decode()


@pytest.mark.asyncio
@pytest.mark.parametrize("paused", [True, False])
async def test_webhook_set_names_the_signing_key(paused: bool) -> None:
    identity = "3" * 26
    document = {"items": [{"name": "orders", "binding_id": identity, "paused": paused}]}

    human, machine = await cli_outputs(
        ["webhook", "set", "feedback", "orders"], json.dumps(document).encode()
    )

    assert human.code == machine.code == 0
    assert json.loads(machine.stdout) == document
    assert f"WEBHOOK_{identity}" in human.stdout.decode()
    assert b"KORA_API_WEBHOOK_SECRETS" in human.stdout
    assert b"Keep the existing" in human.stdout
    assert b"mode 0600 only if absent" in human.stdout
    assert (b"paused" in human.stdout) is paused


@pytest.mark.asyncio
async def test_webhook_set_without_viewer_does_not_assume_a_new_key() -> None:
    command = ["webhook", "set", "feedback", "order_created"]

    human, machine = await cli_outputs(command, b'{"items":[]}')

    assert human.code == machine.code == 0
    assert json.loads(machine.stdout) == {"items": []}
    assert b"Ask a Viewer" in human.stdout
    assert b"Keep the existing WEBHOOK_<binding_id>" in human.stdout
    assert b"mode 0600 only if absent" in human.stdout


@pytest.mark.parametrize(
    ("graph", "trigger", "field"),
    [
        ("feedback", "private-order", "trigger_name"),
        ("feedback", "private" + "a" * 58, "trigger_name"),
        ("_private", "orders", "graph"),
    ],
)
def test_webhook_rejects_invalid_names_without_echoing_them(
    graph: str, trigger: str, field: str, capsys: pytest.CaptureFixture[str]
) -> None:
    command = ["webhook", "set", graph, trigger]
    syntax = (
        "1-64 lowercase ASCII letters, digits or underscores, starting with a letter"
    )

    human = main(command, {})
    text = capsys.readouterr()
    machine = main([*command, "--json"], {})
    raw = capsys.readouterr()

    assert human == machine == 2
    assert text.out == raw.err == ""
    assert field in text.err
    assert syntax in text.err
    assert "private" not in text.err + raw.out
    error = json.loads(raw.out)["error"]
    assert error["code"] == "API003"
    assert error["details"] == {
        "field_path": field,
        "rule": "invalid_id",
        "expected": syntax,
    }


def test_experiment_without_profile_directs_reviewer_to_recorded_team(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    command = ["experiment", "show", "support_topic", "--labels", "--json"]
    env = {"KORA_STATE_DIR": str(tmp_path)}

    code = main(command, env)
    output = capsys.readouterr()

    assert code == 78
    assert output.err == ""
    error = json.loads(output.out)["error"]
    assert error["code"] == "API003"
    message = error["message"]
    assert "recorded team installation" in message
    assert "KORA_URL" in message
    assert "KORA_TOKEN" in message
    assert "kora up" not in message


def test_compile_usage_requires_source_and_retains_structured_refusal(
    capsys: pytest.CaptureFixture[str],
) -> None:
    command = ["compile"]

    help_code = main([*command, "--help"], {})
    usage = capsys.readouterr()
    missing = main([*command, "--format", "json"], {})
    refusal = capsys.readouterr()

    assert help_code == 0
    assert "[path]" not in usage.out
    assert "Local Python graph source.  [required]" in usage.out
    assert missing == 2
    assert refusal.out == ""
    (finding,) = json.loads(refusal.err)["errors"]
    assert finding["code"] == "DSL016"
    assert "source path" in finding["message"]


def artifact_summary(identity: str, at: str, source: str | None) -> dict[str, object]:
    return {
        "id": identity,
        "run_id": RUN,
        "node_instance_id": "node_" + "2" * 26,
        "node_path": "report@2.summarize" if source else None,
        "attempt_id": "att_" + "3" * 26,
        "output_name": "summary",
        "type_name": "StructuredOutput" if source else "AgentSession",
        "contract_digest": "1" * 64,
        "digest": "2" * 64,
        "payload_digest": "3" * 64,
        "size": 12,
        "status": "published",
        "payload_state": "present",
        "worker_id": None,
        "image_digest": None,
        "created_at": at,
        "updated_at": at,
    }


@pytest.mark.asyncio
async def test_lineage_escapes_controls_in_every_edge_label() -> None:
    anchor = "art_" + "1" * 26
    peer_id = "art_" + "2" * 26
    at = "2026-12-18T09:00:00.000000Z"
    artifact = artifact_summary(peer_id, at, "inline")
    artifact.update(output_name="output\x1b", type_name="type\u202e")
    edge = {
        "artifact_version_id": anchor,
        "consumed_artifact_version_id": peer_id,
        "input_name": "input\n",
        "relation": "relation\x7f",
        "artifact": artifact,
        "created_at": at,
    }
    page = {
        "artifact_id": anchor,
        "direction": "upstream",
        "items": [edge],
        "next_cursor": None,
        "observed_at": at,
    }

    command = ["lineage", anchor, "--direction", "upstream"]
    empty = {**page, "items": []}

    human, machine = await cli_outputs(command, json.dumps(page).encode())
    hint, raw = await cli_outputs(command, json.dumps(empty).encode())

    assert hint.code == raw.code == 0
    assert b"No lineage edges." in hint.stdout
    assert b"kora inputs <run_id>" in hint.stdout
    assert b"kora artifacts <run_id>" in hint.stdout
    assert json.loads(raw.stdout) == empty
    assert human.code == machine.code == 0
    assert human.stderr == machine.stderr == b""
    assert json.loads(machine.stdout) == page
    assert human.stdout.decode().splitlines() == [
        f"{anchor} <- {peer_id} "
        r"[input\u000a] (relation\u007f) output\u001b type\u202e"
        f" node=report@2.summarize {artifact['node_instance_id']}"
    ]


@pytest.mark.asyncio
async def test_downstream_lineage_identifies_each_peer_with_or_without_a_path() -> None:
    anchor = "art_" + "1" * 26
    at = "2026-12-18T09:00:00.000000Z"
    first = artifact_summary("art_" + "2" * 26, at, "inline")
    second = artifact_summary("art_" + "3" * 26, at, None)
    second["node_instance_id"] = "node_" + "4" * 26
    page = {
        "artifact_id": anchor,
        "direction": "downstream",
        "items": [
            {
                "artifact_version_id": peer["id"],
                "consumed_artifact_version_id": anchor,
                "input_name": "data",
                "relation": "consumed",
                "artifact": peer,
                "created_at": at,
            }
            for peer in (first, second)
        ],
        "next_cursor": None,
        "observed_at": at,
    }
    command = ["lineage", anchor, "--direction", "downstream"]

    human, machine = await cli_outputs(command, json.dumps(page).encode())

    assert human.code == machine.code == 0
    assert json.loads(machine.stdout) == page
    assert human.stdout.decode().splitlines() == [
        f"{anchor} -> {first['id']} [data] (consumed) summary StructuredOutput "
        f"node=report@2.summarize {first['node_instance_id']}",
        f"{anchor} -> {second['id']} [data] (consumed) summary AgentSession "
        f"{second['node_instance_id']}",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "preview", "expected"),
    [
        ("inline", "Привет 🛒\x7f\u202e", "Привет 🛒\\u007f\\u202e"),
        ("inline", None, "Preview (inline)  null"),
        (None, None, "Preview: not recorded for AgentSession artifacts"),
    ],
)
async def test_artifact_preview_precedes_digests_and_distinguishes_null(
    source: str | None, preview: str | None, expected: str
) -> None:
    identity = "art_" + "2" * 26
    at = "2026-12-18T09:00:00.000000Z"
    document: dict[str, object] = {
        **artifact_summary(identity, at, source),
        "validation_result": {},
        "digest_selection": {},
        "preview_source": source,
        "preview": preview,
        "preview_truncated": False,
        "preview_redacted": False,
    }

    human, machine = await cli_outputs(
        ["artifact", identity], json.dumps(document).encode()
    )

    assert human.code == machine.code == 0
    assert json.loads(machine.stdout) == document
    text = human.stdout.decode()
    assert human.stderr == machine.stderr == b""
    assert ("Step  report@2.summarize\nNode  node_" in text) is bool(source)
    assert "Step  None" not in text
    assert text.index(expected) < text.index("Digest")
    assert "\u202e" not in text
    assert "\x7f" not in text


@pytest.mark.asyncio
async def test_truncated_input_explains_both_limits() -> None:
    document = {
        "run_id": RUN,
        "graph_version_id": "gv_" + "2" * 26,
        "graph": "report",
        "graph_version_number": 1,
        "truncated": True,
        "params": None,
    }

    human, machine = await cli_outputs(["inputs", RUN], json.dumps(document).encode())

    assert human.code == machine.code == 0
    assert json.loads(machine.stdout) == document
    assert b"16 KiB or 32-level preview limit" in human.stdout
    assert b"full saved inputs" in human.stdout


@pytest.mark.asyncio
async def test_personal_runs_omit_absent_target_and_account() -> None:
    at = "2026-12-18T09:00:00.000000Z"
    item = {
        "run_id": RUN,
        "graph": "report",
        "graph_version_id": "gv_" + "2" * 26,
        "status": "pending",
        "target_key": None,
        "initiator": {"kind": "user", "owner": "personal"},
        "graph_account_id": None,
        "graph_account_revision": None,
        "created_at": at,
        "started_at": None,
        "finished_at": None,
    }
    document = {"items": [item], "observed_at": at, "next_cursor": None}

    human, machine = await cli_outputs(["runs"], json.dumps(document).encode())

    assert human.code == machine.code == 0
    assert json.loads(machine.stdout) == document
    assert b"initiator user personal" in human.stdout
    assert b"target" not in human.stdout
    assert b"account" not in human.stdout


def test_invalid_list_options_are_reported_before_client_setup(
    capsys: pytest.CaptureFixture[str],
) -> None:
    instant = "2026-11-05T00:00:00Z"
    invalid_ids = [
        (["events", "run_01ABC"], "run_id"),
        (["result", "run_" + "8" * 26], "run_id"),
        (["cost", "run_0" + "I" * 25], "run_id"),
        (["events", "private/value"], "run_id"),
        (["inputs", "private\n"], "run_id"),
        (["result", "private?"], "run_id"),
        (["actions", "private.42"], "run_id"),
        (["artifacts", "private value"], "run_id"),
        (["cost", "privateé"], "run_id"),
        (["cancel", "private" + "x" * 249, "--preview"], "run_id"),
        (["cancel", "private/value", "--revision", "a" * 64], "run_id"),
        (["artifact", "private/value"], "artifact_id"),
        (["lineage", "", "--direction", "upstream"], "artifact_id"),
    ]
    cases = [
        *invalid_ids,
        (["runs", "--namespace", "private-value"], "namespace"),
        (["runs", "--graph", "private-value"], "graph"),
        (["runs", "--target", "private/value?"], "target"),
        (["runs", "--status", "private-value"], "status"),
        (["runs", "--since", "private-value"], "since"),
        (["runs", "--until", "2026-02-30T00:00:00Z"], "until"),
        (["runs", "--since", instant, "--until", instant], "interval"),
        (["runs", "--limit", "101"], "limit"),
        (["runs", "--limit", "private-value"], "limit"),
        (["runs", "--limit", "privateé"], "limit"),
        (["runs", "--cursor", "private/value"], "cursor"),
        (["runs", "--cursor", "privateé"], "cursor"),
        (["bound-inbox", "--cursor", "private"], "cursor"),
        (
            ["launchable-graphs", "report", "--graph-version", "private"],
            "graph_version",
        ),
        (["cancel", RUN, "--preview", "--cursor", "private"], "cursor"),
        (["inbox", "--cursor", "private"], "cursor"),
        (["bound-inbox", "--status", "private"], "status"),
    ]
    results: list[tuple[int, str, str]] = []
    human_ids: list[tuple[int, str, str]] = []

    for command, _ in cases:
        code = main([*command, "--json"], {})
        out, err = capsys.readouterr()
        results.append((code, out, err))
    for command, _ in invalid_ids:
        code = main(command, {})
        out, err = capsys.readouterr()
        human_ids.append((code, out, err))
    human = main(["runs", "--limit", "private-value"], {})
    output = capsys.readouterr()

    for (_, field), (code, out, err) in zip(cases, results, strict=True):
        assert (code, err) == (2, "")
        error = json.loads(out)["error"]
        assert error["code"] == "API003"
        assert error["details"]["field_path"] == field
        assert error["details"]["expected"]
        assert error["details"]["rule"]
        assert "private" not in out
        assert "run_01ABC" not in out
    for (_, field), (code, out, err) in zip(invalid_ids, human_ids, strict=True):
        assert (code, out) == (2, "")
        assert f"invalid {field}" in err
        expected = (
            "run_ followed by a 26-character ULID"
            if field == "run_id"
            else "1-255 ASCII letters, digits, underscores or hyphens"
        )
        assert expected in err
        assert "run_01ABC" not in err
        assert "private" not in err
    assert human == 2
    assert output.out == ""
    assert "invalid --limit" in output.err
    assert "private" not in output.err


@pytest.mark.asyncio
async def test_database_upgrade_identifies_the_file_and_preserves_revision_stdout(
    tmp_path: Path,
) -> None:
    database = tmp_path / "personal.db"
    environment = {"KORA_DATABASE_URL": f"sqlite+aiosqlite:///{database}"}

    upgraded = await kora(["db", "upgrade"], environment)

    assert upgraded.code == 0
    assert database.is_file()
    assert upgraded.stderr.endswith(f"Upgraded SQLite {database}\n".encode())
    assert len(upgraded.stdout.splitlines()) == 1
    assert str(database).encode() not in upgraded.stdout
