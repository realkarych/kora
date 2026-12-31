import json

import pytest

from kora.__main__ import main
from kora.api.application import create_application
from kora.api.run_list_route import RunListRoute
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from tests.api.run_read_support import authorization, token
from tests.api.support import RequestIds, api_capture, client_for
from tests.cli.process import kora
from tests.client.support import CREDENTIAL, Reader, Writer, peer, read_request, reply
from tests.db.seed import Seeder
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["api_capture"]


@pytest.mark.asyncio
async def test_repeated_filters_match_http_before_client_configuration(
    database: Database, api_capture: Capture
) -> None:
    async with database.transaction() as writer:
        namespace = await Seeder(writer).namespace()
    await token(database, namespace)
    clock = AuthorityClock()
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        run_list=RunListRoute(database, clock),
    )
    filters = [
        ("status", "succeeded", "cancelled"),
        ("graph", "private", "report"),
        ("limit", "2", "1"),
    ]

    async with client_for(app) as client:
        remote = [
            await client.get(
                "/api/v1/namespaces/default/runs",
                params=[(name, first), (name, second)],
                headers=authorization(),
            )
            for name, first, second in filters
        ]
        local = [
            await kora(["runs", "--" + name, first, "--json", f"--{name}={second}"], {})
            for name, first, second in filters
        ]

    for (field, _, _), response, result in zip(filters, remote, local, strict=True):
        assert response.status_code == 422
        assert (result.code, result.stderr) == (2, b"")
        error = json.loads(result.stdout)["error"]
        assert error["origin"] == "client"
        assert error["code"] == response.json()["error"]["code"] == "API003"
        assert (
            error["details"]
            == response.json()["error"]["details"]
            == {
                "field_path": field,
                "rule": "unsupported_option",
                "expected": "supply only once",
            }
        )
        assert b"private" not in result.stdout


@pytest.mark.parametrize(
    ("command", "option"),
    [
        (["run", "missing.py"], "--idempotency-key"),
        (["run", "missing.py"], "--state-dir"),
        (["deploy", "missing.py"], "--state-dir"),
        (["trigger", "report"], "--graph-version"),
        (["trigger", "report"], "--timeout"),
        (["schedule", "set", "report"], "--cron"),
        (["schedule", "set", "report"], "--misfire"),
        (["schedule", "set", "report"], "--misfire-grace"),
        (["launchable-graphs", "report"], "--graph-version"),
        (
            ["set-default", "report", "--graph-version", "new"],
            "--expected-graph-version",
        ),
        (["runs"], "--status"),
        (["runs"], "--target"),
        (["runs"], "--since"),
        (["runs"], "--until"),
        (["runs"], "--cursor"),
        (["runs"], "--namespace"),
    ],
)
def test_duplicate_option_is_rejected_before_other_validation(
    command: list[str], option: str, capsys: pytest.CaptureFixture[str]
) -> None:
    arguments = [*command, f"{option}=private", option, "private"]

    code = main(arguments, {})
    human = capsys.readouterr()
    machine_code = main([*arguments, "--json"], {})
    machine = capsys.readouterr()

    assert code == machine_code == 2
    assert human.out == machine.err == ""
    assert option in human.err
    assert "only once" in human.err
    assert "private" not in human.err + machine.out
    error = json.loads(machine.out)["error"]
    assert error["code"] == "API003"
    assert error["details"] == {
        "field_path": option[2:].replace("-", "_"),
        "rule": "unsupported_option",
        "expected": "supply only once",
    }


@pytest.mark.asyncio
async def test_ambiguous_replay_never_reaches_the_service() -> None:
    receipt = {
        "outcome": "accepted",
        "status": "pending",
        "run_id": "run_" + "1" * 26,
        "graph_version_id": "gv_" + "2" * 26,
    }
    requests: list[bytes] = []
    command = [
        "trigger",
        "report",
        "--json",
        "--param",
        'first="--idempotency-key"',
        "--param=second=2",
    ]
    original = ["--idempotency-key", "original-key"]
    other = ["--idempotency-key=other-key"]

    async def handle(reader: Reader, writer: Writer) -> None:
        requests.append(await read_request(reader))
        status = b"HTTP/1.1 201 Created" if len(requests) == 1 else b"HTTP/1.1 200 OK"
        reply(writer, json.dumps(receipt).encode(), status)

    async with peer(handle) as api:
        env = {
            "KORA_URL": api.url,
            "KORA_TOKEN": CREDENTIAL,
            "KORA_NAMESPACE": "default",
        }

        accepted = await kora([*command, *original], env)
        ambiguous = await kora([*command, *other, *original], env)
        reversed_keys = await kora([*command, *original, *other], env)
        replay = await kora([*command, *original], env)

    assert accepted.code == replay.code == 0
    assert json.loads(accepted.stdout) == json.loads(replay.stdout) == receipt
    assert len(requests) == 2
    for request in requests:
        assert json.loads(request.partition(b"\r\n\r\n")[2])["params"] == {
            "first": "--idempotency-key",
            "second": 2,
        }
    for result in (ambiguous, reversed_keys):
        assert (result.code, result.stderr) == (2, b"")
        assert (
            json.loads(result.stdout)["error"]["details"]["field_path"]
            == "idempotency_key"
        )
        assert b"original-key" not in result.stdout
        assert b"other-key" not in result.stdout


@pytest.mark.parametrize(
    "args",
    [
        ["session", "--json", "--json"],
        ["plugins", "list", "--json", "--json"],
        ["eval", "review", "--json", "--json"],
        ["run", "graph.py", "--private-value", "--json"],
        ["runs", "--json", "--limit"],
        ["result", "--json"],
        ["--", "result", "--json"],
        ["launchable-graphs", "--topology", "--json"],
    ],
)
def test_usage_errors_are_machine_readable(
    args: list[str], capfd: pytest.CaptureFixture[str]
) -> None:
    environment: dict[str, str] = {}

    code = main(args, environment)
    output = capfd.readouterr()

    assert code == 2
    assert json.loads(output.out)["error"]["code"] == "API003"
    assert "private-value" not in output.out + output.err
    assert "Usage:" not in output.err


@pytest.mark.parametrize("formats", [("json", "yaml"), ("yaml", "json")])
def test_compile_rejects_repeated_format(
    formats: tuple[str, str], capfd: pytest.CaptureFixture[str]
) -> None:
    first, second = formats
    args = ["compile", "missing.py", "--format", first, f"--format={second}"]

    code = main(args, {})
    output = capfd.readouterr()

    assert code == 2
    assert "--format" in output.err
    assert output.out == ""


@pytest.mark.parametrize(
    "args", [["--version", "--version"], ["eval", "--help", "--help"]]
)
def test_duplicate_eager_options_are_rejected(
    args: list[str], capfd: pytest.CaptureFixture[str]
) -> None:
    environment: dict[str, str] = {}

    code = main(args, environment)
    output = capfd.readouterr()

    assert code == 2
    assert "Duplicate" in output.err
    assert output.out == ""
