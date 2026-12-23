import asyncio
import errno
import json
import os
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import sqlite3
import ssl
import sys
import tempfile
from collections.abc import AsyncGenerator
from contextlib import ExitStack, asynccontextmanager, closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal

import httpx
import pytest
from sqlalchemy import update

from kora.api.console_routes import CSRF, SESSION
from kora.api.console_routes import REDEMPTION as REDEMPTION_HEADERS
from kora.db.connection import Database, DatabaseSettings
from kora.db.reads import TokenRow, token_by_digest
from kora.db.tables import api_token
from kora.db.tokens import authentication_errors, revoke_token
from kora.db.transactions import raise_private_metadata_error
from kora.ir.json import JsonObject, parse_json_object
from kora.models.console import LOGIN_LINK_PATH, CurrentSessionPage, LoginLinkReceipt
from kora.models.errors import ApiErrorEnvelope
from kora.models.run_events import RunEventPage
from kora.models.runs import AcceptedRun
from tests.api.console_browser_children import (
    BrowserStderrOverflow,
    adopt_fixture_children,
    fixture_pidfd,
    release_adopted,
    run_node,
    signal_owned,
    wait_stopped,
)
from tests.api.serving_lifecycle_child import serving_event
from tests.api.test_packaging import (
    HTTPS_ORIGIN,
    LOOPBACK,
    SERVE_TIMEOUT,
    TLS_EVENTS_NAMESPACE,
    WEB_ROOT,
    api_command,
    api_environment,
    assert_private_channels,
    cli_event_page,
    diagnostics,
    https_client_environment,
    https_environment,
    installed_cli,
    installed_core,
    installed_operating_mcp,
    mcp_event_page,
    observed_page,
    raw_event_page,
    read_bound_port,
    terminate_installed_api,
    unused_loopback_port,
)
from tests.api.test_standalone_startup import MAIN, deploy, read_credentials, running
from tests.client.support import TlsMaterial, write_tls_material
from tests.db.seed import START, Seeder
from tests.db.test_run_event_reads import SYSTEM, EventScope, seed_event, seed_run
from tests.plugins.authentication.support import seed_case
from tests.support.databases import (
    copy_sqlite_template,
    encoded_sqlite_settings,
    prepare_sqlite_template,
    sqlite_settings,
)

PAGE_SIZE = 20
EVENT_TIME = datetime(2026, 10, 20, 22, 30, 0, 123456, UTC)
PRIVATE_PAYLOAD = "private-installed-browser-event-payload"
INERT_EVENT = "<img src=x onerror=alert(1)>"
OPENER_PRIVATE_MARKER = "private-installed-browser-mcp-override"
TRUST_BUNDLE = Path("/etc/ssl/certs/ca-certificates.crt")
REDEMPTION = re.compile(r"/api/v1/auth/session/[0-9a-f]{64}")
SECRET_PATH = re.compile(rb"/api/v1/auth/session/[0-9a-f]{64}")
SAFE_CAPTURE = re.compile(
    r"(?:(?:(?:retry|navigation)-)?report\.json|(?:timeline|account|interrupted|recovered|destination)-"
    r"(?:light|dark)-(?:1280|768|375)\.png)"
)
OWNED_HELPERS = (
    "awk",
    "basename",
    "cat",
    "cut",
    "dirname",
    "egrep",
    "find",
    "grep",
    "head",
    "id",
    "mkdir",
    "readlink",
    "sed",
    "sort",
    "touch",
    "tr",
    "uname",
    "which",
    "xdg-mime",
)


@dataclass(frozen=True)
class BrowserData:
    run_id: str
    empty_run: str
    denied_run: str
    first_credential: str
    second_credential: str
    first_token: str
    second_token: str
    event_ids: tuple[str, ...]
    scope: EventScope


async def seed_data(database: Database) -> BrowserData:
    personal = await seed_case(database, TLS_EVENTS_NAMESPACE)
    successor = await seed_case(database, "installed_browser_successor")
    owner = personal.principal
    first_credential, second_credential = secrets.token_hex(32), secrets.token_hex(32)
    async with database.transaction() as writer:
        for principal, credential in (
            (owner, first_credential),
            (successor.principal, second_credential),
        ):
            await writer.execute(
                update(api_token)
                .where(api_token.c.id == principal.token_id)
                .values(
                    digest=sha256(credential.encode()).hexdigest(),
                    namespaces=owner.model_dump(mode="json")["namespaces"],
                )
            )
        namespace = owner.namespaces[0].namespace_id
        seed = Seeder(writer)
        graph = await seed.graph(namespace)
        version = await seed.graph_version(graph)
        run = await seed.run(namespace, graph, version)
        empty_run = await seed.run(namespace, graph, version)
        node = await seed.node(run, "installed")
        attempt = await seed.attempt(node)
        denied = await seed_run(writer, "installed_browser_denied")
        scope = EventScope(namespace, run, node, attempt)
        attribution: JsonObject = {
            "kind": "user",
            "owner": owner.owner,
            "token_id": owner.token_id,
        }
        event_ids = tuple(f"{index:026d}" for index in range(1, PAGE_SIZE + 2))
        for index, event_id in enumerate(event_ids):
            await seed_event(
                writer,
                scope,
                attribution if index % 2 else SYSTEM,
                0,
                event_id=event_id,
                payload={"private": PRIVATE_PAYLOAD},
                kind=INERT_EVENT if index == PAGE_SIZE else "run.created",
                at=EVENT_TIME,
            )
    return BrowserData(
        f"run_{run}",
        f"run_{empty_run}",
        f"run_{denied.run_id}",
        first_credential,
        second_credential,
        owner.token_id,
        successor.principal.token_id,
        tuple(f"event_{event_id}" for event_id in reversed(event_ids)),
        scope,
    )


@dataclass
class PrivateChannels:
    markers: set[bytes]
    captured: list[bytes]
    stage: str = "setup"
    checks: list[str] = field(default_factory=list[str])
    owners: set[bytes] = field(default_factory=set[bytes])
    event_outputs: list[bytes] = field(default_factory=list[bytes])

    def add_marker(self, value: str) -> None:
        assert len(value) > 16
        self.markers.add(value.encode())

    def publish(self, capture: Path, output: Path) -> None:
        channels = [*self.captured]
        files = sorted(capture.iterdir())
        for path in files:
            assert SAFE_CAPTURE.fullmatch(path.name)
            assert not path.is_symlink()
            assert path.is_file()
            assert path.stat().st_size <= 4 * 1024 * 1024
            channels.append(path.read_bytes())
        for channel in channels:
            assert_private_channels(channel, b"", tuple(self.markers))
            for owner in self.owners:
                expected = 0
                if any(channel is result for result in self.event_outputs):
                    page = RunEventPage.model_validate_json(channel)
                    expected = sum(
                        item.actor.owner.encode() == owner
                        for item in page.items
                        if item.actor.kind != "system"
                    )
                assert channel.count(owner) == expected
            assert not SECRET_PATH.search(channel), (
                "An output channel exposed a redemption path."
            )
        for path in files:
            shutil.copyfile(path, output / path.name)


@dataclass(frozen=True)
class NativeOpener:
    conditions: dict[str, str]
    handler: Path
    handoff: Path
    override_used: Path

    @classmethod
    def provision(cls, root: Path) -> "NativeOpener":
        home, config, data, config_dirs, data_dirs, helpers = (
            root / name
            for name in (
                "opener-home",
                "opener-config",
                "opener-data",
                "opener-config-dirs",
                "opener-data-dirs",
                "opener-helpers",
            )
        )
        for directory in (home, config, data, config_dirs, data_dirs, helpers):
            directory.mkdir(mode=0o700)
        for name in OWNED_HELPERS:
            target = Path("/usr/bin") / name
            assert target.is_file()
            (helpers / name).symlink_to(target)
        handoff = data / "kora-handoff"
        receiver = helpers / "accept-url"
        receiver.write_text(
            "#!/bin/sh\n"
            'test "$#" -eq 1 || exit 78\n'
            'test "${KORA_TOKEN+x}${KORA_MCP_TOKEN+x}${BROWSER+x}" = "" || exit 78\n'
            'test "${#1}" -le 2048 || exit 78\n'
            'umask 077\nset -C\nprintf "%s\\n" "$1" > "$XDG_DATA_HOME/kora-handoff"\n'
            'if test -p "$XDG_DATA_HOME/kora-release"; then\n'
            'printf "%s\\n" "$$" > "$XDG_DATA_HOME/kora-handler"\n'
            'IFS= read -r released < "$XDG_DATA_HOME/kora-release"\nfi\n',
            encoding="utf-8",
        )
        receiver.chmod(0o700)
        override = helpers / "ambient-browser"
        override_used = data / "unexpected-opener"
        override.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" unexpected > "$XDG_DATA_HOME/unexpected-opener"\n',
            encoding="utf-8",
        )
        override.chmod(0o700)
        applications = data / "applications"
        applications.mkdir(mode=0o700)
        (config / "mimeapps.list").write_text(
            "[Default Applications]\nx-scheme-handler/https=kora-fixture.desktop;\n",
            encoding="utf-8",
        )
        handler = applications / "kora-fixture.desktop"
        handler.write_text(
            "[Desktop Entry]\nType=Application\nName=Kora fixture\n"
            f"Exec={shlex.quote(str(receiver))} %u\nNoDisplay=true\n",
            encoding="utf-8",
        )
        return cls(
            {
                "HOME": str(home),
                "XDG_CONFIG_HOME": str(config),
                "XDG_DATA_HOME": str(data),
                "XDG_CONFIG_DIRS": str(config_dirs),
                "XDG_DATA_DIRS": str(data_dirs),
                "PATH": str(helpers),
                "XDG_CURRENT_DESKTOP": "generic",
                "DISPLAY": ":99",
                "BROWSER": str(override),
                "KORA_MCP_TOKEN": OPENER_PRIVATE_MARKER,
                "LANG": "C.UTF-8",
            },
            handler,
            handoff,
            override_used,
        )

    async def open(
        self,
        python: Path,
        directory: Path,
        environment: dict[str, str],
        run_id: str | None,
        channels: PrivateChannels,
        *,
        mode: Literal["open", "missing", "held"] = "open",
    ) -> str | None:
        assert not self.handoff.exists()
        disabled = self.handler.with_suffix(".disabled")
        if mode == "missing":
            self.handler.rename(disabled)
        try:
            result = await installed_cli(
                python,
                directory,
                {**environment, **self.conditions},
                ["open"]
                if run_id is None
                else ["open", run_id, "--namespace", environment["KORA_NAMESPACE"]],
            )
        finally:
            if mode == "missing":
                disabled.rename(self.handler)
        channels.captured.extend((result.stdout, result.stderr))
        assert not self.override_used.exists()
        outcome, stderr = {
            "open": ("opened", []),
            "missing": ("opener_refused", [b"kora: could not open the browser."]),
            "held": (
                "opener_unconfirmed",
                [b"kora: browser handoff is unconfirmed. Check for the opened tab."],
            ),
        }[mode]
        assert result.code == int(mode != "open")
        assert result.stdout == b""
        assert [
            line for line in result.stderr.splitlines() if not line.startswith(b"{")
        ] == stderr
        assert [
            record["outcome"]
            for record in diagnostics(result.stderr)
            if record["event"] == "cli.open.finished"
        ] == [outcome]
        if mode == "missing":
            assert not self.handoff.exists()
            return None
        assert self.handoff.is_file()
        assert self.handoff.stat().st_mode & 0o777 == 0o600
        assert 0 < self.handoff.stat().st_size <= 2049
        url = self.handoff.read_text(encoding="ascii").removesuffix("\n")
        self.handoff.unlink()
        origin = environment["KORA_URL"]
        assert url.startswith(origin)
        assert REDEMPTION.fullmatch(url.removeprefix(origin))
        channels.add_marker(url)
        channels.add_marker(url.rsplit("/", 1)[1])
        return url

    async def check_unconfirmed(
        self,
        python: Path,
        root: Path,
        environment: dict[str, str],
        run_id: str,
        channels: PrivateChannels,
        preserve: frozenset[int],
    ) -> None:
        release = self.handoff.with_name("kora-release")
        identity = self.handoff.with_name("kora-handler")
        os.mkfifo(release, mode=0o600)
        try:
            assert await self.open(
                python, root, environment, run_id, channels, mode="held"
            )
            raw_pid = identity.read_bytes()
            assert len(raw_pid) <= 12
            pid = int(raw_pid)
            descriptor = fixture_pidfd(pid)
            try:
                assert not select.select([descriptor], [], [], 0)[0]
                async with asyncio.timeout(5):
                    while True:
                        try:
                            writer = os.open(release, os.O_WRONLY | os.O_NONBLOCK)
                        except OSError as error:
                            if error.errno != errno.ENXIO:
                                raise
                            await asyncio.sleep(0)
                        else:
                            break
                try:
                    assert os.write(writer, b"release\n") == 8
                finally:
                    os.close(writer)
                await release_adopted(preserve, terminate=False)
                assert select.select([descriptor], [], [], 0)[0] == [descriptor]
            finally:
                os.close(descriptor)
        finally:
            await release_adopted(preserve)
            release.unlink()
            identity.unlink(missing_ok=True)
        channels.checks.append("native-opener-unconfirmed-settled")


async def bounded_channel(reader: asyncio.StreamReader) -> bytes:
    captured = bytearray()
    while chunk := await reader.read(8192):
        captured.extend(chunk)
        assert len(captured) <= 64 * 1024
    return bytes(captured)


@asynccontextmanager
async def installed_listener(
    python: Path,
    root: Path,
    settings: DatabaseSettings,
    material: TlsMaterial,
    channels: PrivateChannels,
) -> AsyncGenerator[tuple[str, int]]:
    port = unused_loopback_port()
    profile = https_environment(material, port)
    process = await asyncio.create_subprocess_exec(
        *api_command(python, port),
        cwd=root,
        env={**api_environment(str(settings.url)), **profile, "KORA_API_CONSOLE": "1"},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert process.stdout is not None
    assert process.stderr is not None
    collector: asyncio.Task[bytes] | None = None
    early = b""
    try:
        bound_port, early = await read_bound_port(process)
        assert bound_port == port
        collector = asyncio.create_task(bounded_channel(process.stderr))
        yield profile[HTTPS_ORIGIN], process.pid
    finally:
        if collector is None:
            stdout, trailing = await terminate_installed_api(process)
        else:
            if process.returncode is None:
                process.terminate()
            try:
                async with asyncio.timeout(SERVE_TIMEOUT):
                    stdout, trailing = (
                        await bounded_channel(process.stdout),
                        await collector,
                    )
                    await process.wait()
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
        stderr = early + trailing
        channels.captured.extend((stdout, stderr))
        assert stdout == b""
        assert process.returncode == 0
        received = diagnostics(stderr)
        assert sum(record["event"] == "api.serving_stopped" for record in received) == 1
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind((LOOPBACK, port))
            probe.listen()


async def installed_session_page(
    client: httpx.AsyncClient, data: BrowserData, channels: PrivateChannels
) -> str:
    issued = await client.post(
        LOGIN_LINK_PATH,
        headers={"authorization": "Bearer " + data.first_credential},
        json={"namespace": TLS_EVENTS_NAMESPACE, "run_id": data.run_id},
    )
    assert issued.status_code == 201
    url = LoginLinkReceipt.model_validate_json(issued.content).url
    channels.add_marker(url)
    path = httpx.URL(url).path
    assert REDEMPTION.fullmatch(path)
    channels.add_marker(path.rsplit("/", 1)[1])
    redeemed = await client.get(path, headers=REDEMPTION_HEADERS)
    assert redeemed.status_code == 303
    session = client.cookies[SESSION]
    channels.add_marker(session)
    channels.add_marker(client.cookies[CSRF])
    response = await client.get(
        "/api/v1/auth/current-session", headers={"sec-fetch-site": "same-origin"}
    )
    check_session_grants(response)
    return session


def check_session_grants(response: httpx.Response) -> None:
    assert response.status_code == 200
    page = CurrentSessionPage.model_validate_json(response.content)
    assert page.owner == "private-authentication-owner-" + TLS_EVENTS_NAMESPACE
    assert page.approve
    assert page.platform
    assert page.next_cursor is None
    assert [item.model_dump() for item in page.items] == [
        {"name": TLS_EVENTS_NAMESPACE, "transcripts": True}
    ]


async def canonical_page(
    python: Path,
    root: Path,
    client: httpx.AsyncClient,
    environment: dict[str, str],
    data: BrowserData,
) -> RunEventPage:
    async with installed_operating_mcp(python, root, environment) as mcp:
        observations = (
            await observed_page(
                raw_event_page(
                    client, data.run_id, data.first_credential, None, PAGE_SIZE
                )
            ),
            await observed_page(
                cli_event_page(python, root, environment, data.run_id, None, PAGE_SIZE)
            ),
            await observed_page(mcp_event_page(mcp, data.run_id, None, PAGE_SIZE)),
        )
    canonical = observations[0].page
    assert canonical.next_cursor
    assert tuple(event.id for event in canonical.items) == data.event_ids[:PAGE_SIZE]
    for observed in observations:
        assert observed.began <= observed.page.observed_at <= observed.ended
        assert observed.page.items == canonical.items
        assert observed.page.next_cursor == canonical.next_cursor
    return canonical


async def send_json(writer: asyncio.StreamWriter, value: JsonObject) -> None:
    line = json.dumps(value, separators=(",", ":")).encode() + b"\n"
    assert len(line) <= 64 * 1024
    writer.write(line)
    await writer.drain()


def accept_markers(message: JsonObject, channels: PrivateChannels) -> str:
    assert set(message) == {"type", "values"}
    assert message["type"] == "markers"
    markers = message.get("values")
    assert isinstance(markers, list)
    assert len(markers) == 2
    session, csrf = markers
    assert isinstance(session, str)
    assert isinstance(csrf, str)
    assert session != csrf
    for marker in (session, csrf):
        assert re.fullmatch(r"[0-9a-f]{64}", marker)
        channels.add_marker(marker)
    return session


async def browser_authorities(
    database: Database, data: BrowserData
) -> tuple[TokenRow, TokenRow]:
    async with database.read_transaction() as reader:
        try:
            first = await token_by_digest(
                reader, sha256(data.first_credential.encode()).hexdigest()
            )
            second = await token_by_digest(
                reader, sha256(data.second_credential.encode()).hexdigest()
            )
        except authentication_errors(database):
            raise_private_metadata_error(
                RuntimeError("Installed authority read failed.")
            )
    assert first is not None
    assert second is not None
    assert first.id == data.first_token
    assert second.id == data.second_token
    return first, second


async def check_private_authority_failure(root: Path, data: BrowserData) -> None:
    settings = encoded_sqlite_settings(root / "unmigrated.sqlite", "UTF-8")
    database = Database(settings)
    try:
        with pytest.raises(RuntimeError) as refused:
            await browser_authorities(database, data)
        assert refused.value.args == ("Installed authority read failed.",)
        assert refused.value.__cause__ is None
        assert refused.value.__context__ is None
    finally:
        await database.close()


async def retry_exchange(
    process: asyncio.subprocess.Process,
    launch: JsonObject,
    client: httpx.AsyncClient,
    channels: PrivateChannels,
) -> None:
    assert process.stdin is not None
    assert process.stdout is not None
    await send_json(process.stdin, launch)
    message = parse_json_object(json.loads(await process.stdout.readline()))
    session = accept_markers(message, channels)
    headers = {"sec-fetch-site": "same-origin", "cookie": f"{SESSION}={session}"}
    path = "/api/v1/auth/current-session"
    check_session_grants(await client.get(path, headers=headers))
    await send_json(process.stdin, {"authorized": True})
    finished = await process.stdout.readline()
    assert json.loads(finished) == {"type": "finish"}
    channels.captured.append(finished)
    assert await process.stdout.readline() == b""
    stale = await client.get(path, headers=headers)
    assert stale.status_code == 401
    assert (
        ApiErrorEnvelope.model_validate_json(stale.content).error.code.value == "API009"
    )
    channels.checks.append("retry-session-released")


async def browser_exchange(
    process: asyncio.subprocess.Process,
    launch: JsonObject,
    database: Database,
    python: Path,
    root: Path,
    opener: NativeOpener,
    environment: dict[str, str],
    second_environment: dict[str, str],
    data: BrowserData,
    context: ssl.SSLContext,
    channels: PrivateChannels,
) -> None:
    assert process.stdin is not None
    assert process.stdout is not None
    await send_json(process.stdin, launch)
    next_action = ["append-event", "relogin", "expire", "revoke", "finish"]
    async with asyncio.timeout(125):
        while line := await process.stdout.readline():
            message = parse_json_object(json.loads(line))
            if message.get("type") == "markers":
                accept_markers(message, channels)
                continue
            channels.captured.append(line)
            assert next_action
            assert message == {"type": next_action.pop(0)}
            action = message["type"]
            if action == "expire":
                async with database.transaction() as writer:
                    await writer.execute(
                        update(api_token)
                        .where(api_token.c.id == data.first_token)
                        .values(expires_at=START)
                    )
            if action in ("relogin", "expire"):
                url = await opener.open(
                    python,
                    root,
                    environment if action == "relogin" else second_environment,
                    data.run_id,
                    channels,
                )
                assert url is not None
                await send_json(process.stdin, {"url": url})
            elif action == "append-event":
                async with database.transaction() as writer:
                    newest = await seed_event(
                        writer,
                        data.scope,
                        SYSTEM,
                        0,
                        event_id=f"{PAGE_SIZE + 2:026d}",
                        at=EVENT_TIME,
                    )
                async with httpx.AsyncClient(
                    base_url=environment["KORA_URL"],
                    verify=context,
                    trust_env=False,
                    timeout=SERVE_TIMEOUT,
                ) as client:
                    observed = await observed_page(
                        raw_event_page(
                            client, data.run_id, data.first_credential, None, PAGE_SIZE
                        )
                    )
                latest = observed.page
                assert observed.began <= latest.observed_at <= observed.ended
                assert latest.next_cursor is not None
                assert tuple(event.id for event in latest.items) == (
                    f"event_{newest}",
                    *data.event_ids[: PAGE_SIZE - 1],
                )
                await send_json(
                    process.stdin,
                    {"page": parse_json_object(latest.model_dump(mode="json"))},
                )
            elif action == "revoke":
                async with database.transaction() as writer:
                    await revoke_token(writer, data.second_token)
                await send_json(process.stdin, {"revoked": True})
    assert not next_action


async def check_browser_recovery(
    node: str,
    root: Path,
    environment: dict[str, str],
    channels: PrivateChannels,
    mode: Literal["overflow", "forced"],
) -> None:
    home = root / f"ownership-{mode}"
    home.mkdir(mode=0o700)
    children: list[asyncio.subprocess.Process] = []
    browser_descriptors: list[int] = []
    with ExitStack() as descriptors:

        async def exercise(
            process: asyncio.subprocess.Process, node_descriptor: int | None
        ) -> None:
            assert process.stdout is not None
            assert process.stdin is not None
            children.append(process)
            line = await asyncio.wait_for(process.stdout.readline(), SERVE_TIMEOUT)
            assert len(line) <= 12
            browser_pid = int(line)
            assert os.getpgid(browser_pid) == browser_pid
            descriptor = fixture_pidfd(browser_pid)
            descriptors.callback(os.close, descriptor)
            browser_descriptors.append(descriptor)
            assert not select.select([descriptor], [], [], 0)[0]
            if mode == "overflow":
                process.stdin.write(b"x")
                await process.stdin.drain()
                await process.stdout.read(1)
            else:
                assert node_descriptor is not None
                signal_owned(node_descriptor, signal.SIGSTOP)
                await wait_stopped(node_descriptor)
                raise asyncio.CancelledError

        try:
            await run_node(
                node,
                WEB_ROOT / "tests/browser/installed-ownership-probe.ts",
                (mode,),
                root,
                {**environment, "HOME": str(home), "TMPDIR": str(home)},
                exercise,
                grace=1,
            )
        except BrowserStderrOverflow:
            assert mode == "overflow"
            expected = -signal.SIGTERM
        except asyncio.CancelledError:
            assert mode == "forced"
            expected = -signal.SIGKILL
        else:
            raise AssertionError("Browser failure probe unexpectedly completed.")
        [child] = children
        [descriptor] = browser_descriptors
        assert child.returncode == expected
        assert select.select([descriptor], [], [], 0)[0] == [descriptor]
    channels.checks.append(f"browser-{mode}-settled")


def browser_environment(root: Path) -> dict[str, str]:
    return {
        "HOME": str(root),
        "PATH": os.defpath,
        "LANG": "C.UTF-8",
        "PLAYWRIGHT_BROWSERS_PATH": os.environ.get(
            "PLAYWRIGHT_BROWSERS_PATH",
            str(Path.home() / ".cache/ms-playwright"),
        ),
    }


async def schedule_example(
    python: Path, root: Path, channels: PrivateChannels
) -> tuple[str, str, RunEventPage, RunEventPage]:
    async with running(python, root, channels.captured) as (origin, child):
        cli, mcp = await read_credentials(child)
        for credential in (cli, mcp):
            channels.add_marker(credential)
            channels.add_marker(sha256(credential.encode()).hexdigest())
        environment = {
            "KORA_URL": origin,
            "KORA_NAMESPACE": "default",
            "KORA_TOKEN": cli,
        }
        version = await deploy(python, root, environment)
        started = await installed_cli(
            python,
            root,
            environment,
            [
                "trigger",
                "skeleton",
                "--graph-version",
                version.graph_version_id,
                "--idempotency-key",
                "first-browser-run",
                "--json",
            ],
        )
        channels.captured.extend((started.stderr, started.stdout))
        assert started.code == 0
        run_id = AcceptedRun.model_validate_json(started.stdout).run_id
        assert child.stderr is not None
        observed: list[dict[object, object]] = []
        async with asyncio.timeout(SERVE_TIMEOUT):
            await serving_event(
                child.stderr,
                "scheduler.transition",
                outcome="admitted",
                observed=observed,
            )
        channels.captured.append(json.dumps(observed).encode())
        result = await installed_cli(
            python, root, environment, ["events", run_id, "--json"]
        )
        channels.captured.extend((result.stderr, result.stdout))
        assert result.code == 0
        page = RunEventPage.model_validate_json(result.stdout)
        channels.event_outputs.append(result.stdout)
        assert page.next_cursor is None
        assert sorted(event.kind for event in page.items) == [
            "node.queued",
            "node.ready",
            "run.created",
            "run.started",
        ]
        assert all(event.run_id == run_id for event in page.items)

        second = await installed_cli(
            python,
            root,
            environment,
            [
                "trigger",
                "skeleton",
                "--graph-version",
                version.graph_version_id,
                "--idempotency-key",
                "second-browser-run",
                "--json",
            ],
        )
        channels.captured.extend((second.stderr, second.stdout))
        assert second.code == 0
        other = AcceptedRun.model_validate_json(second.stdout).run_id
        assert other != run_id
        async with asyncio.timeout(SERVE_TIMEOUT):
            while True:
                history = await installed_cli(
                    python, root, environment, ["events", other, "--json"]
                )
                channels.captured.extend((history.stderr, history.stdout))
                assert history.code == 0
                waiting = RunEventPage.model_validate_json(history.stdout)
                channels.event_outputs.append(history.stdout)
                if any(item.kind == "node.waiting" for item in waiting.items):
                    break
        assert waiting.next_cursor is None
        assert sorted(item.kind for item in waiting.items) == [
            "node.ready",
            "node.waiting",
            "run.created",
            "run.started",
        ]
        assert all(
            item.run_id == other and item.attempt_id is None for item in waiting.items
        )
        assert {item.id for item in waiting.items}.isdisjoint(
            item.id for item in page.items
        )
        [node] = {
            item.node_instance_id
            for item in waiting.items
            if item.kind.startswith("node.")
        }
        assert node is not None
        assert all(node != item.node_instance_id for item in page.items)
    return cli, run_id, page, waiting


def installed_owner(root: Path, channels: PrivateChannels) -> str:
    with closing(sqlite3.connect(root / MAIN, timeout=0)) as observer:
        [(owner,)] = observer.execute(
            "SELECT owner FROM bootstrap_initialization WHERE singleton = 1"
        )
    assert isinstance(owner, str)
    assert len(owner) > 16
    channels.owners.add(owner.encode())
    return owner


async def inspect_account(
    python: Path,
    root: Path,
    output: Path,
    material: TlsMaterial,
    channels: PrivateChannels,
) -> None:
    root.mkdir(mode=0o700)
    output.mkdir(mode=0o700)
    capture = root / "browser-evidence"
    capture.mkdir(mode=0o700)
    node = shutil.which("node")
    assert node is not None
    channels.stage = "empty-installation"
    async with running(python, root, channels.captured) as (_, child):
        cli, mcp = await read_credentials(child)
        for credential in (cli, mcp):
            channels.add_marker(credential)
            channels.add_marker(sha256(credential.encode()).hexdigest())
    owner = installed_owner(root, channels)
    settings = sqlite_settings(root / MAIN)
    database = Database(settings)
    try:
        async with installed_listener(python, root, settings, material, channels) as (
            origin,
            server_pid,
        ):
            environment = https_client_environment(
                origin, cli, bundle=material.authority
            )
            environment["KORA_NAMESPACE"] = "unused-for-session"
            opener = NativeOpener.provision(root)
            url = await opener.open(python, root, environment, None, channels)
            assert url is not None
            channels.stage = "session-chromium"

            async def exchange(
                process: asyncio.subprocess.Process, _descriptor: int | None
            ) -> None:
                assert process.stdin is not None
                assert process.stdout is not None
                await send_json(
                    process.stdin,
                    {
                        "journey": "access",
                        "owner": owner,
                        "origin": origin,
                        "url": url,
                        "authority": str(material.authority),
                        "root": str(root),
                        "output": str(capture),
                    },
                )
                async with asyncio.timeout(125):
                    accept_markers(
                        parse_json_object(json.loads(await process.stdout.readline())),
                        channels,
                    )
                    for action in ("many", "empty"):
                        line = await process.stdout.readline()
                        assert json.loads(line) == {"type": action}
                        async with database.transaction() as writer:
                            seed = Seeder(writer)
                            keys = (
                                [
                                    await seed.namespace(
                                        f"account_{index}" if index else "a"
                                    )
                                    for index in reversed(range(102))
                                ]
                                if action == "many"
                                else []
                            )
                            changed = await writer.execute(
                                update(api_token)
                                .where(
                                    api_token.c.digest
                                    == sha256(cli.encode()).hexdigest()
                                )
                                .values(
                                    namespaces=[
                                        {
                                            "namespace_id": key,
                                            "transcripts": index % 2 == 0,
                                        }
                                        for index, key in enumerate(keys)
                                    ],
                                    approve=False,
                                    platform=True,
                                )
                            )
                            assert changed.rowcount == 1
                        await send_json(process.stdin, {"changed": action})
                    assert json.loads(await process.stdout.readline()) == {
                        "type": "finish"
                    }
                    assert await process.stdout.readline() == b""

            code, stderr = await run_node(
                node,
                WEB_ROOT / "tests/browser/run-history.ts",
                (),
                root,
                browser_environment(root),
                exchange,
                preserve=frozenset({server_pid}),
            )
            channels.captured.append(stderr)
            assert code == 0
    finally:
        await database.close()
        channels.publish(capture, output)
    channels.checks.append("no-run-session")


async def inspect_navigation(
    python: Path,
    node: str,
    root: Path,
    material: TlsMaterial,
    channels: PrivateChannels,
    opener: NativeOpener,
    cli: str,
    owner: str,
    original: RunEventPage,
    waiting: RunEventPage,
) -> None:
    channels.stage = "navigation-listener"
    settings = sqlite_settings(root / MAIN)
    context = ssl.create_default_context(cafile=str(material.authority))
    async with installed_listener(python, root, settings, material, channels) as (
        origin,
        server_pid,
    ):
        async with httpx.AsyncClient(
            base_url=origin, verify=context, trust_env=False, timeout=SERVE_TIMEOUT
        ) as client:
            for expected in (original, waiting):
                response = await client.get(
                    f"/api/v1/namespaces/default/runs/{expected.items[0].run_id}/events",
                    params={"limit": PAGE_SIZE},
                    headers={"Authorization": f"Bearer {cli}"},
                )
                assert response.status_code == 200
                observed = RunEventPage.model_validate_json(response.content)
                assert observed.items == expected.items
                assert observed.next_cursor is None
        environment = https_client_environment(origin, cli, bundle=material.authority)
        environment["KORA_NAMESPACE"] = "default"
        run_id = original.items[0].run_id
        url = await opener.open(python, root, environment, run_id, channels)
        assert url is not None
        entry = await opener.open(python, root, environment, None, channels)
        assert entry is not None

        async def exchange(
            process: asyncio.subprocess.Process, _descriptor: int | None
        ) -> None:
            assert process.stdin is not None
            assert process.stdout is not None
            await send_json(
                process.stdin,
                {
                    "journey": "navigation",
                    "entry": entry,
                    "owner": owner,
                    "origin": origin,
                    "url": url,
                    "authority": str(material.authority),
                    "root": str(root),
                    "output": str(root / "browser-evidence"),
                    "run_id": run_id,
                    "namespace": "default",
                    "page": parse_json_object(original.model_dump(mode="json")),
                    "other_page": parse_json_object(waiting.model_dump(mode="json")),
                },
            )
            sessions: set[str] = set()
            for _ in range(2):
                message = await process.stdout.readline()
                sessions.add(
                    accept_markers(parse_json_object(json.loads(message)), channels)
                )
            assert len(sessions) == 2
            assert await process.stdout.readline() == b'{"type":"finish"}\n'
            assert await process.stdout.readline() == b""

        channels.stage = "navigation-chromium"
        code, stderr = await run_node(
            node,
            WEB_ROOT / "tests/browser/run-history.ts",
            (),
            root,
            browser_environment(root),
            exchange,
            preserve=frozenset({server_pid}),
        )
        channels.captured.append(stderr)
        assert not stderr
        assert code == 0
    channels.checks.append("scheduled-run-navigation")


async def inspect_scheduled_run(
    python: Path,
    root: Path,
    output: Path,
    material: TlsMaterial,
    channels: PrivateChannels,
) -> None:
    root.mkdir(mode=0o700)
    output.mkdir(mode=0o700)
    capture = root / "browser-evidence"
    capture.mkdir(mode=0o700)
    node = shutil.which("node")
    assert node is not None
    channels.stage = "schedule-example"
    try:
        cli, run_id, original, waiting = await schedule_example(python, root, channels)
        owner = installed_owner(root, channels)
        settings = sqlite_settings(root / MAIN)
        opener = NativeOpener.provision(root)
        await inspect_navigation(
            python,
            node,
            root,
            material,
            channels,
            opener,
            cli,
            owner,
            original,
            waiting,
        )
        channels.stage = "reopen-example"
        async with installed_listener(python, root, settings, material, channels) as (
            origin,
            server_pid,
        ):
            context = ssl.create_default_context(cafile=str(material.authority))
            async with httpx.AsyncClient(
                base_url=origin, verify=context, trust_env=False, timeout=SERVE_TIMEOUT
            ) as client:
                response = await client.get(
                    f"/api/v1/namespaces/default/runs/{run_id}/events",
                    params={"limit": PAGE_SIZE},
                    headers={"Authorization": f"Bearer {cli}"},
                )
                assert response.status_code == 200
                page = RunEventPage.model_validate_json(response.content)
                assert page.items == original.items
                assert page.next_cursor is None
            environment = https_client_environment(
                origin, cli, bundle=material.authority
            )
            environment["KORA_NAMESPACE"] = "default"
            url = await opener.open(python, root, environment, run_id, channels)
            assert url is not None
            channels.stage = "scheduled-chromium"

            async def exchange(
                process: asyncio.subprocess.Process, _descriptor: int | None
            ) -> None:
                assert process.stdin is not None
                assert process.stdout is not None
                await send_json(
                    process.stdin,
                    {
                        "journey": "scheduled",
                        "other_page": parse_json_object(
                            waiting.model_dump(mode="json")
                        ),
                        "owner": owner,
                        "origin": origin,
                        "url": url,
                        "authority": str(material.authority),
                        "root": str(root),
                        "output": str(capture),
                        "run_id": run_id,
                        "namespace": "default",
                        "page": parse_json_object(page.model_dump(mode="json")),
                    },
                )
                async with asyncio.timeout(125):
                    line = await process.stdout.readline()
                    assert line
                    accept_markers(parse_json_object(json.loads(line)), channels)
                    assert json.loads(await process.stdout.readline()) == {
                        "type": "switch"
                    }
                    database = Database(settings)
                    try:
                        for action in ("switch", "remove"):
                            async with database.transaction() as writer:
                                change = (
                                    update(api_token)
                                    .where(
                                        api_token.c.digest
                                        == sha256(cli.encode()).hexdigest()
                                    )
                                    .values(approve=False)
                                )
                                if action == "remove":
                                    change = change.values(namespaces=[])
                                result = await writer.execute(change)
                                assert result.rowcount == 1
                            if action == "switch":
                                replacement = await opener.open(
                                    python, root, environment, None, channels
                                )
                                assert replacement is not None
                                await send_json(process.stdin, {"url": replacement})
                                accept_markers(
                                    parse_json_object(
                                        json.loads(await process.stdout.readline())
                                    ),
                                    channels,
                                )
                                assert json.loads(await process.stdout.readline()) == {
                                    "type": "remove"
                                }
                            else:
                                await send_json(process.stdin, {"removed": True})
                    finally:
                        await database.close()
                    assert await process.stdout.readline() == b'{"type":"finish"}\n'
                    assert await process.stdout.readline() == b""

            code, stderr = await run_node(
                node,
                WEB_ROOT / "tests/browser/run-history.ts",
                (),
                root,
                browser_environment(root),
                exchange,
                preserve=frozenset({server_pid}),
            )
            channels.captured.append(stderr)
            assert code == 0
        with closing(sqlite3.connect(root / MAIN, timeout=0)) as observer:
            assert observer.execute("PRAGMA journal_mode=DELETE").fetchone() == (
                "delete",
            )
    finally:
        channels.publish(capture, output)
    channels.checks.append("scheduled-run-inspection")


async def inspect_attempt_history(
    python: Path,
    root: Path,
    output: Path,
    material: TlsMaterial,
    channels: PrivateChannels,
    template: Path,
) -> None:
    channels.stage = "attempt-history"
    root.mkdir(mode=0o700)
    output.mkdir(mode=0o700)
    capture = root / "browser-evidence"
    capture.mkdir(mode=0o700)
    node = shutil.which("node")
    assert node is not None
    settings = copy_sqlite_template(template, root / "attempt.sqlite")
    database = Database(settings)
    credential = secrets.token_hex(32)
    digest = sha256(credential.encode()).hexdigest()
    owner = "installed-attempt-" + secrets.token_hex(16)
    channels.add_marker(credential)
    channels.add_marker(digest)
    channels.owners.add(owner.encode())
    try:
        principal = (await seed_case(database, TLS_EVENTS_NAMESPACE)).principal
        namespace = principal.namespaces[0].namespace_id
        token = principal.token_id
        async with database.transaction() as writer:
            await writer.execute(
                update(api_token)
                .where(api_token.c.id == token)
                .values(digest=digest, owner=owner)
            )
            seed = Seeder(writer)
            graph = await seed.graph(namespace)
            run = await seed.run(namespace, graph, await seed.graph_version(graph))
            instance = await seed.node(run, "recorded")
            first = EventScope(namespace, run, instance, await seed.attempt(instance))
            second = EventScope(
                namespace, run, instance, await seed.attempt(instance, number=2)
            )
            actor: JsonObject = {"kind": "user", "owner": owner, "token_id": token}
            for index in range(1, 2 * PAGE_SIZE + 2):
                await seed_event(
                    writer,
                    first if index in (1, PAGE_SIZE + 2, 2 * PAGE_SIZE + 1) else second,
                    SYSTEM if index % 2 else actor,
                    0,
                    event_id=f"{index:026d}",
                    kind="attempt.started",
                    at=EVENT_TIME,
                    payload={"private": PRIVATE_PAYLOAD},
                )

        run_id = f"run_{run}"
        context = ssl.create_default_context(cafile=str(material.authority))
        async with (
            installed_listener(python, root, settings, material, channels) as (
                origin,
                server_pid,
            ),
            httpx.AsyncClient(
                base_url=origin, verify=context, trust_env=False, timeout=SERVE_TIMEOUT
            ) as client,
        ):

            async def read(cursor: str | None) -> RunEventPage:
                return await raw_event_page(
                    client, run_id, credential, cursor, PAGE_SIZE
                )

            latest = await read(None)
            assert latest.next_cursor
            middle = await read(latest.next_cursor)
            assert middle.next_cursor
            end = await read(middle.next_cursor)
            assert end.next_cursor is None
            assert [len(page.items) for page in (latest, middle, end)] == [
                PAGE_SIZE,
                PAGE_SIZE,
                1,
            ]
            assert (
                latest.items[0].attempt_id
                == latest.items[-1].attempt_id
                == end.items[0].attempt_id
            )
            assert latest.items[0].attempt_id != middle.items[0].attempt_id
            assert all(
                item.attempt_id == middle.items[0].attempt_id for item in middle.items
            )
            environment = https_client_environment(
                origin, credential, bundle=material.authority
            )
            opener = NativeOpener.provision(root)
            url = await opener.open(python, root, environment, run_id, channels)
            assert url is not None

            async def exchange(
                process: asyncio.subprocess.Process, _descriptor: int | None
            ) -> None:
                assert process.stdin is not None
                assert process.stdout is not None
                await send_json(
                    process.stdin,
                    {
                        "journey": "attempt",
                        "origin": origin,
                        "url": url,
                        "authority": str(material.authority),
                        "root": str(root),
                        "output": str(capture),
                        "run_id": run_id,
                        "namespace": TLS_EVENTS_NAMESPACE,
                        "page": parse_json_object(latest.model_dump(mode="json")),
                        "earlier_page": parse_json_object(
                            middle.model_dump(mode="json")
                        ),
                        "end_page": parse_json_object(end.model_dump(mode="json")),
                        "owner": owner,
                    },
                )
                accept_markers(
                    parse_json_object(json.loads(await process.stdout.readline())),
                    channels,
                )
                assert await process.stdout.readline() == b'{"type":"append-event"}\n'
                async with database.transaction() as connection:
                    await seed_event(
                        connection,
                        second,
                        SYSTEM,
                        0,
                        event_id=f"{2 * PAGE_SIZE + 2:026d}",
                        at=EVENT_TIME,
                    )
                changed = await read(None)
                assert changed.items[1:] == latest.items[:-1]
                assert changed.next_cursor
                previous = await read(changed.next_cursor)
                assert previous.items[0] == latest.items[-1]
                await send_json(
                    process.stdin,
                    {
                        "page": parse_json_object(changed.model_dump(mode="json")),
                        "previous": parse_json_object(previous.model_dump(mode="json")),
                    },
                )
                assert await process.stdout.readline() == b'{"type":"remove"}\n'
                async with database.transaction() as connection:
                    result = await connection.execute(
                        update(api_token)
                        .where(api_token.c.id == token)
                        .values(namespaces=[])
                    )
                    assert result.rowcount == 1
                await send_json(process.stdin, {"removed": True})
                assert await process.stdout.readline() == b'{"type":"finish"}\n'
                assert await process.stdout.readline() == b""

            channels.stage = "attempt-chromium"
            async with asyncio.timeout(125):
                code, stderr = await run_node(
                    node,
                    WEB_ROOT / "tests/browser/run-history.ts",
                    (),
                    root,
                    browser_environment(root),
                    exchange,
                    preserve=frozenset({server_pid}),
                )
            channels.captured.append(stderr)
            assert not stderr
            assert code == 0
            assert (capture / "report.json").is_file()
        channels.checks.append("attempt-history")
    finally:
        await database.close()
        channels.publish(capture, output)
    with closing(sqlite3.connect(root / "attempt.sqlite", timeout=0)) as observer:
        assert observer.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        assert observer.execute("SELECT count(*) FROM event").fetchone() == (
            2 * PAGE_SIZE + 2,
        )


async def exercise_browser(
    python: Path,
    root: Path,
    output: Path,
    settings: DatabaseSettings,
    material: TlsMaterial,
    channels: PrivateChannels,
) -> None:
    channels.stage = "database"
    capture = root / "browser-evidence"
    capture.mkdir(mode=0o700)
    database = Database(settings)
    node = shutil.which("node")
    assert node is not None
    variables = browser_environment(root)
    trust = sha256(TRUST_BUNDLE.read_bytes()).digest()
    try:
        data = await seed_data(database)
        for credential in (data.first_credential, data.second_credential):
            channels.add_marker(credential)
            channels.add_marker(sha256(credential.encode()).hexdigest())
        channels.stage = "authority-read-refusal"
        await check_private_authority_failure(root, data)
        channels.checks.append("authority-read-refusal-private")
        channels.stage = "browser-recovery"
        await check_browser_recovery(node, root, variables, channels, "overflow")
        await check_browser_recovery(node, root, variables, channels, "forced")
        channels.stage = "listener"
        async with installed_listener(python, root, settings, material, channels) as (
            origin,
            server_pid,
        ):
            preserve = frozenset({server_pid})
            channels.stage = "surface-parity"
            environment = https_client_environment(
                origin,
                data.first_credential,
                bundle=material.authority,
            )
            context = ssl.create_default_context(cafile=str(material.authority))
            async with httpx.AsyncClient(
                base_url=origin,
                verify=context,
                trust_env=False,
                timeout=SERVE_TIMEOUT,
            ) as client:
                canonical = await canonical_page(
                    python, root, client, environment, data
                )
                assert canonical.next_cursor is not None
                earlier = await raw_event_page(
                    client,
                    data.run_id,
                    data.first_credential,
                    canonical.next_cursor,
                    PAGE_SIZE,
                )
                assert (
                    tuple(event.id for event in earlier.items)
                    == data.event_ids[PAGE_SIZE:]
                )
                assert earlier.next_cursor is None
            channels.stage = "native-opener"
            opener = NativeOpener.provision(root)
            await opener.open(
                python, root, environment, data.run_id, channels, mode="missing"
            )
            await opener.check_unconfirmed(
                python, root, environment, data.run_id, channels, preserve
            )
            history: JsonObject = {
                "authority": str(material.authority),
                "root": str(root),
                "output": str(capture),
                "run_id": data.run_id,
                "namespace": TLS_EVENTS_NAMESPACE,
                "page": parse_json_object(canonical.model_dump(mode="json")),
                "earlier_page": parse_json_object(earlier.model_dump(mode="json")),
            }
            channels.stage = "retry-listener"
            authorities = await browser_authorities(database, data)
            retry_url = await opener.open(
                python, root, environment, data.run_id, channels
            )
            assert retry_url is not None
            retry_launch: JsonObject = {
                **history,
                "origin": origin,
                "url": retry_url,
                "journey": "retry",
                "empty_run": data.empty_run,
            }
            deadline = asyncio.get_running_loop().time() + 125
            async with (
                asyncio.timeout_at(deadline),
                httpx.AsyncClient(
                    base_url=origin,
                    verify=context,
                    trust_env=False,
                    timeout=SERVE_TIMEOUT,
                ) as client,
            ):

                async def retry(
                    process: asyncio.subprocess.Process, _descriptor: int | None
                ) -> None:
                    await retry_exchange(process, retry_launch, client, channels)

                code, stderr = await run_node(
                    node,
                    WEB_ROOT / "tests/browser/run-history.ts",
                    (),
                    root,
                    variables,
                    retry,
                    preserve=preserve,
                )
                assert not stderr
                assert code == 0
                assert {path.name for path in capture.iterdir()} == {
                    "retry-report.json",
                    *(
                        f"{state}-{theme}-{width}.png"
                        for state in ("interrupted", "recovered")
                        for theme in ("light", "dark")
                        for width in (1280, 768, 375)
                    ),
                }
                for cursor, expected in (
                    (None, canonical),
                    (canonical.next_cursor, earlier),
                ):
                    observed = await raw_event_page(
                        client, data.run_id, data.first_credential, cursor, PAGE_SIZE
                    )
                    assert observed.items == expected.items
                    assert observed.next_cursor == expected.next_cursor
                channels.checks.append("retry-history-preserved")
                if await browser_authorities(database, data) != authorities:
                    raise ValueError("The retry visit changed installed authority.")
                channels.checks.append("retry-grants-preserved")
        channels.stage = "browser-listener"
        async with installed_listener(python, root, settings, material, channels) as (
            origin,
            server_pid,
        ):
            preserve = frozenset({server_pid})
            environment = https_client_environment(
                origin, data.first_credential, bundle=material.authority
            )
            second_environment = https_client_environment(
                origin,
                data.second_credential,
                bundle=material.authority,
            )
            url = await opener.open(python, root, environment, data.run_id, channels)
            assert url is not None
            channels.stage = "chromium"
            launch: JsonObject = {
                **history,
                "origin": origin,
                "url": url,
                "empty_run": data.empty_run,
                "denied_run": data.denied_run,
                "inert_event": INERT_EVENT,
            }

            async def exchange(
                process: asyncio.subprocess.Process, _descriptor: int | None
            ) -> None:
                await browser_exchange(
                    process,
                    launch,
                    database,
                    python,
                    root,
                    opener,
                    environment,
                    second_environment,
                    data,
                    context,
                    channels,
                )

            async with asyncio.timeout_at(deadline):
                code, stderr = await run_node(
                    node,
                    WEB_ROOT / "tests/browser/run-history.ts",
                    (),
                    root,
                    variables,
                    exchange,
                    preserve=preserve,
                )
            channels.captured.append(stderr)
            assert code == 0
            assert (capture / "report.json").is_file()
            assert (capture / "retry-report.json").is_file()
            channels.stage = "shutdown"
    finally:
        await database.close()
        assert sha256(TRUST_BUNDLE.read_bytes()).digest() == trust
        channels.publish(capture, output)
    assert settings.sqlite_path is not None
    with closing(sqlite3.connect(settings.sqlite_path, timeout=0)) as observer:
        assert observer.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        assert observer.execute("SELECT count(*) FROM event").fetchone() == (
            PAGE_SIZE + 2,
        )


async def run(
    python: Path,
    root: Path,
    output: Path,
    settings: DatabaseSettings,
    material: TlsMaterial,
    channels: PrivateChannels,
) -> None:
    task = asyncio.current_task()
    assert task is not None
    loop = asyncio.get_running_loop()
    for number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(number, task.cancel)
    adopt_fixture_children()
    try:
        await inspect_account(
            python, root / "access", output / "access", material, channels
        )
        await inspect_scheduled_run(
            python, root / "scheduled", output / "scheduled", material, channels
        )
        assert settings.sqlite_path is not None
        await inspect_attempt_history(
            python,
            root / "attempt",
            output / "attempt",
            material,
            channels,
            settings.sqlite_path,
        )
        await exercise_browser(python, root, output, settings, material, channels)
    finally:
        await release_adopted()


def browser_failure_reason(error: BaseException) -> str:
    if isinstance(error, asyncio.CancelledError):
        return "interrupted"
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return "deadline"
    if isinstance(error, AssertionError):
        return "invalid-evidence"
    if isinstance(error, httpx.HTTPError):
        return "http"
    if isinstance(error, OSError):
        return "system"
    return "operation-failed"


def test_installed_console_browser(core_wheel: Path) -> None:
    output_root = Path(
        os.environ.get("KORA_BROWSER_OUTPUT", WEB_ROOT.parent / "measurements/browser")
    ).resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    output = Path(tempfile.mkdtemp(prefix="installed-", dir=output_root))
    channels = PrivateChannels(
        {PRIVATE_PAYLOAD.encode(), OPENER_PRIVATE_MARKER.encode()}, []
    )
    try:
        with tempfile.TemporaryDirectory(prefix="kora-installed-browser-") as private:
            root = Path(private)
            python = installed_core(core_wheel, root, serve=True, mcp=True)
            settings = copy_sqlite_template(
                prepare_sqlite_template(root), root / "browser.sqlite"
            )
            material = write_tls_material(root)
            asyncio.run(run(python, root, output, settings, material, channels))
    except (
        AssertionError,
        OSError,
        RuntimeError,
        ValueError,
        TimeoutError,
        httpx.HTTPError,
        asyncio.CancelledError,
    ) as error:
        status = "failed"
        failure = {
            "event": "installed-browser-failure",
            "code": browser_failure_reason(error),
        }
        sys.stdout.write(json.dumps(failure) + "\n")
    else:
        status = "passed"
    report = json.dumps(
        {
            "event": "installed-browser",
            "status": status,
            "stage": channels.stage,
            "checks": channels.checks,
        }
    )
    (output / "fixture-report.json").write_text(report + "\n", encoding="ascii")
    sys.stdout.write(report + "\n")
    assert status == "passed"
