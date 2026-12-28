import asyncio
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest

from kora.cli.app import CLI_COMPONENT
from kora.cli.open_console import (
    OPENERS,
    browser_command,
    launch_browser,
    open_console_command,
)
from kora.client import KoraClient
from kora.client.errors import ClientError, Failure
from kora.conformance.capture import captured
from kora.models.console import LOGIN_LINK_PATH, REDEEM_PATH, LoginSelection
from kora.observability import Level, LoggingSettings
from kora.protocols.time import SystemClock
from tests.cli.process import kora
from tests.client.support import (
    CREDENTIAL,
    Reader,
    Writer,
    peer,
    read_request,
    reply,
    tls_pair,
)

SELECTED = LoginSelection(namespace="default", run_id="run_" + "0" * 26)
ONE_TIME_CODE = "a" * 64
EXCHANGE_PATH = REDEEM_PATH.format(code=ONE_TIME_CODE)


@pytest.mark.asyncio
@pytest.mark.parametrize("tls", [False, True])
@pytest.mark.parametrize("run", [None, SELECTED.run_id])
async def test_kora_open_hands_the_exact_link_to_the_desktop(
    tmp_path: Path, tls: bool, run: str | None
) -> None:
    context, bundle = tls_pair(tmp_path) if tls else (None, None)
    requests: list[bytes] = []
    handoffs: list[tuple[str, tuple[str, ...]]] = []

    async def handle(reader: Reader, writer: Writer) -> None:
        requests.append(await read_request(reader))
        reply(writer, json.dumps({"url": link}).encode(), b"HTTP/1.1 201 Created")
        await writer.drain()

    def launch(
        url: str, opener: tuple[str, ...], environment: Mapping[str, str]
    ) -> bool:
        handoffs.append((url, opener))
        return True

    with captured(
        CLI_COMPONENT,
        LoggingSettings(level=Level.DEBUG),
        "open-test",
        SystemClock().now,
    ) as capture:
        async with peer(handle, context) as entry:
            link = entry.url + EXCHANGE_PATH
            environment = {
                "KORA_TOKEN": CREDENTIAL,
                "KORA_URL": entry.url,
                "KORA_NAMESPACE": SELECTED.namespace,
            }
            if bundle is not None:
                environment["KORA_CA_BUNDLE"] = str(bundle)

            await asyncio.to_thread(
                open_console_command,
                environment,
                capture.diagnostics,
                run,
                None,
                launch=launch,
            )
            capture.finish()

    assert handoffs == [(link, (OPENERS[sys.platform],))]
    [request] = requests
    header, body = request.split(b"\r\n\r\n")
    assert header.startswith(f"POST {LOGIN_LINK_PATH} HTTP/1.1\r\n".encode())
    assert f"Bearer {CREDENTIAL}".encode() in header
    expected = SELECTED.model_dump() if run else {"destination": "session"}
    assert json.loads(body) == expected
    assert CREDENTIAL.encode() not in capture.reader.data
    assert ONE_TIME_CODE.encode() not in capture.reader.data


@pytest.mark.asyncio
@pytest.mark.parametrize("tls", [False, True])
@pytest.mark.parametrize(
    "value",
    [
        "foreign-port",
        "foreign-host",
        "scheme",
        "query",
        "encoded-path",
        "extra-segment",
    ],
)
async def test_open_console_client_only_returns_the_exact_login_link(
    tmp_path: Path, value: str, tls: bool
) -> None:
    context, bundle = tls_pair(tmp_path) if tls else (None, None)
    requests: list[bytes] = []

    async def handle(reader: Reader, writer: Writer) -> None:
        requests.append(await read_request(reader))
        port = entry.port
        origin = entry.url
        urls = {
            "foreign-port": origin.rsplit(":", 1)[0]
            + (":1" if port != 1 else ":2")
            + EXCHANGE_PATH,
            "foreign-host": entry.origin("127.0.0.2") + EXCHANGE_PATH,
            "scheme": ("http:" if tls else "https:")
            + origin.split(":", 1)[1]
            + EXCHANGE_PATH,
            "query": origin + EXCHANGE_PATH + "?other=1",
            "encoded-path": origin + EXCHANGE_PATH.replace("/api/", "/%61pi/"),
            "extra-segment": origin + EXCHANGE_PATH + "/extra",
        }
        reply(
            writer, json.dumps({"url": urls[value]}).encode(), b"HTTP/1.1 201 Created"
        )
        await writer.drain()

    async with (
        peer(handle, context) as entry,
        KoraClient(entry.url, CREDENTIAL, ca_bundle=bundle) as client,
    ):
        with pytest.raises(ClientError) as rejected:
            await client.issue_console_login_link(SELECTED)

    assert rejected.value.reason is Failure.SCHEMA
    [request] = requests
    header, body = request.split(b"\r\n\r\n")
    assert header.startswith(f"POST {LOGIN_LINK_PATH} HTTP/1.1\r\n".encode())
    assert json.loads(body) == SELECTED.model_dump()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "origin",
    [
        "http://127.0.0.1",
        "http://127.0.0.1:08480",
        "http://127.0.0.1:0",
        "http://127.0.0.1:65536",
        "http://127.0.0.2:8480",
        "http://localhost:8480",
        "http://team.example.invalid:8480",
    ],
)
async def test_console_client_refuses_untrusted_http_before_sending(
    origin: str,
) -> None:
    selection = SELECTED

    with pytest.raises(ClientError) as refused:
        async with KoraClient(origin, CREDENTIAL) as client:
            await client.issue_console_login_link(selection)

    assert refused.value.reason is Failure.DESTINATION_POLICY


@pytest.mark.asyncio
@pytest.mark.parametrize("trusted", [True, False])
async def test_kora_open_link_failure_uses_fixed_output(
    tmp_path: Path, trusted: bool
) -> None:

    context, bundle = tls_pair(
        tmp_path, address="127.0.0.1" if trusted else "127.0.0.2"
    )
    requests: list[bytes] = []

    async def handle(reader: Reader, writer: Writer) -> None:
        requests.append(await read_request(reader))
        body = json.dumps(
            {
                "error": {
                    "code": "API009",
                    "message": "Authentication is required.",
                    "location": None,
                    "retryable": False,
                    "details": {},
                    "request_id": "req_refused",
                }
            }
        ).encode()
        reply(writer, body, b"HTTP/1.1 401 Unauthorized")
        await writer.drain()

    async with peer(handle, context) as endpoint:
        result = await kora(
            ["open", SELECTED.run_id, "--namespace", SELECTED.namespace],
            {
                "KORA_URL": endpoint.url,
                "KORA_TOKEN": CREDENTIAL,
                "KORA_CA_BUNDLE": str(bundle),
            },
        )

    assert len(requests) == int(trusted)
    assert result.code == 1
    assert result.stdout == b""
    if trusted:
        assert result.stderr == b"kora: could not obtain a browser sign-in link.\n"
    else:
        assert result.stderr == (
            b"kora: CLT001: TLS certificate verification failed. Check KORA_CA_BUNDLE. "
            b"Kora ignores SSL_CERT_FILE.\n"
        )
    assert str(bundle).encode() not in result.stderr
    assert endpoint.url.encode() not in result.stderr
    assert CREDENTIAL.encode() not in result.stderr


@pytest.mark.asyncio
async def test_open_refuses_a_namespace_without_a_run_before_configuration() -> None:
    result = await kora(["open", "--namespace", "default"], {})

    assert result.code == 2
    assert result.stdout == b""
    assert b"--namespace requires a run." in result.stderr


def test_native_opener_does_not_inherit_private_descriptors(tmp_path: Path) -> None:
    private = tmp_path / "private-marker"
    private.write_bytes(b"private native file")
    opener = tmp_path / "opener"
    with private.open("rb") as marker:
        descriptor = marker.fileno()
        os.set_inheritable(descriptor, True)
        expected_identity = os.fstat(descriptor).st_ino
        opener.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "try:\n"
            f"    identity = os.fstat({descriptor}).st_ino\n"
            "except OSError:\n"
            "    sys.exit(0)\n"
            f"sys.exit(int(identity == {expected_identity}))\n",
            encoding="utf-8",
        )
        opener.chmod(0o700)

        outcome = launch_browser("https://127.0.0.1/", (str(opener),), {})

        assert outcome is True
        assert os.get_inheritable(descriptor)
        assert marker.read() == b"private native file"


@pytest.mark.parametrize(
    ("browser", "name"),
    [
        ("chrome", "Google Chrome"),
        ("arc", "Arc"),
        ("safari", "Safari"),
        ("Firefox", "Firefox"),
        ("/Applications/Google Chrome.app", "/Applications/Google Chrome.app"),
    ],
)
def test_macos_application_is_a_single_argument(browser: str, name: str) -> None:
    environment = {"PATH": "/unused"}

    command = browser_command(browser, "darwin", environment)

    assert command == ("/usr/bin/open", "-a", name)


@pytest.mark.parametrize(
    "browser",
    [
        "--args",
        "firefox --private",
        "a;b",
        "a\nb",
        "$(id)",
        "./chrome",
        "../chrome",
        "",
        "x|y",
        "x\x00",
    ],
)
def test_invalid_browser_is_never_a_command(browser: str) -> None:
    environment = {"PATH": "/usr/bin"}

    with pytest.raises(ValueError, match="browser") as refused:
        browser_command(browser, "darwin", environment)

    assert browser not in str(refused.value) or not browser


def test_linux_browser_uses_absolute_search_directories(tmp_path: Path) -> None:
    browser = tmp_path / ".local" / "google-chrome"
    browser.parent.mkdir()
    browser.symlink_to(sys.executable)
    environment = {"PATH": f".:{browser.parent}"}

    command = browser_command("chrome", "linux", environment)
    absolute = browser_command(str(browser), "linux", environment)

    assert command == absolute == (str(browser),)


@pytest.mark.asyncio
async def test_open_prints_only_the_link_or_uses_the_selected_executable(
    tmp_path: Path,
) -> None:
    browser = tmp_path / "my browser"
    destination = tmp_path / "handoff"
    browser.write_text(
        f"#!{sys.executable}\nimport os, sys\n"
        "assert 'KORA_TOKEN' not in os.environ and len(sys.argv) == 2\n"
        f"with open({str(destination)!r}, 'a') as out:\n"
        "    print(sys.argv[1], file=out)\n"
    )
    browser.chmod(0o700)
    requests: list[bytes] = []

    async def handle(reader: Reader, writer: Writer) -> None:
        requests.append(await read_request(reader))
        reply(writer, json.dumps({"url": link}).encode(), b"HTTP/1.1 201 Created")
        await writer.drain()

    async with peer(handle) as api:
        link = api.url + EXCHANGE_PATH
        env = {
            "KORA_URL": api.url,
            "KORA_TOKEN": CREDENTIAL,
            "KORA_BROWSER": str(browser),
            "KORA_NAMESPACE": "default",
        }

        printed = await kora(["open", SELECTED.run_id, "--no-open"], env)
        selected = await kora(["open"], env)
        override = await kora(
            ["open", "--browser", str(browser)], env | {"KORA_BROWSER": "--bad"}
        )
        refused = await kora(["open", "--browser", "chrome --args"], env)

    assert printed.code == selected.code == override.code == 0
    assert printed.stdout == (link + "\n").encode()
    assert (
        printed.stderr
        == selected.stdout
        == selected.stderr
        == override.stdout
        == override.stderr
        == b""
    )
    assert refused.code == 2
    assert not refused.stdout
    assert len(requests) == 3
    assert destination.read_text().splitlines() == [link, link]
