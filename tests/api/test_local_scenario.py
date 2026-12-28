import asyncio
import errno
import io
import json
import os
import ssl
import sys
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select

from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import REDEMPTION
from kora.api.exchange import COMPONENT
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.serving import ApiServer, ServingFailure, ServingRefusal
from kora.client import KoraClient
from kora.client.errors import ApiError
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import artifact_version, attempt, usage_record
from kora.ir.agent_workspace import DEFAULT_OPTIONS, HarnessOptions
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObject
from kora.models.console import LOGIN_LINK_PATH, LoginSelection, SessionSelection
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.models.worker_claims import WorkerClaim
from kora.plugins.harness.codex.chatgpt import ChatGPTTurn
from kora.plugins.harness.codex.personal import PersonalClosure, run_gated_chatgpt_turn
from kora.plugins.harness.workspace import AgentWorkspace
from kora.protocols.harness import EventSink
from kora.protocols.time import SystemClock
from kora.runner.identity import IdentityObservation
from kora.standalone._startup import (
    CredentialOutputRequired,
    prepare_database,
    prepare_directory,
    prepare_local_state,
)
from kora.standalone.console import InstalledConsole
from kora.standalone.personal_exchange import PersonalClient
from kora.standalone.personal_service import (
    PersonalService,
    PersonalStartupRefusal,
    classify_executable_error,
    executable_refusal,
    personal_console,
    serve_personal,
)
from kora.standalone.personal_worker import PersonalWorker
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, lifespan, storage_dir
from tests.api.test_console_sessions import CURRENT_SESSION, LOGOUT, SAME_ORIGIN
from tests.api.test_packaging import https_environment, unused_loopback_port
from tests.cli.test_compile_command import compile_json
from tests.client.support import write_tls_material
from tests.plugins.harness.codex.test_app_server_errors import CANARY
from tests.plugins.harness.codex.test_personal import server
from tests.support.databases import copy_sqlite_template

__all__ = ["api_capture", "preparer", "storage_dir"]


@pytest.mark.parametrize("prepared", [False, True])
def test_missing_personal_output_preserves_first_issuance(
    storage_dir: Path, sqlite_template: Path, api_capture: Capture, prepared: bool
) -> None:
    clock = SystemClock()
    if prepared:
        settings, _ = prepare_directory(storage_dir)
        copy_sqlite_template(sqlite_template, settings.sqlite_path)
    output = io.StringIO()
    closed = io.StringIO()
    closed.close()
    diagnostics = api_capture.diagnostics

    with pytest.raises(CredentialOutputRequired):
        prepare_local_state(storage_dir, clock, diagnostics, None)
    with pytest.raises(CredentialOutputRequired):
        prepare_local_state(storage_dir, clock, diagnostics, closed)
    with open(os.devnull) as read_only, pytest.raises(CredentialOutputRequired):
        prepare_local_state(storage_dir, clock, diagnostics, read_only)
    with os.fdopen(os.open(os.devnull, os.O_RDONLY), "w") as redirected:
        with pytest.raises(CredentialOutputRequired):
            prepare_local_state(storage_dir, clock, diagnostics, redirected)
    with open(os.devnull, "w") as discarded, pytest.raises(CredentialOutputRequired):
        prepare_local_state(storage_dir, clock, diagnostics, discarded)
    initialized = prepare_local_state(storage_dir, clock, diagnostics, output)
    restarted = prepare_local_state(storage_dir, clock, diagnostics, None)
    with open(os.devnull, "w") as discarded:
        quiet = prepare_local_state(storage_dir, clock, diagnostics, discarded)

    assert restarted == initialized
    assert quiet == initialized
    assert [line.partition("=")[0] for line in output.getvalue().splitlines()] == [
        "KORA_TOKEN",
        "KORA_MCP_TOKEN",
    ]


def test_personal_console_requires_complete_tls_for_https_and_webhooks(
    tmp_path: Path,
) -> None:
    port = 8480
    default = {"KORA_PERSONAL_CODEX": "/unused"}
    tls = https_environment(write_tls_material(tmp_path), port)
    enabled = {**default, **tls, "KORA_API_CONSOLE": "1"}
    invalid = [
        ({**default, **tls}, ServingRefusal.CONSOLE_CONFIGURATION),
        (
            {**default, "KORA_API_WEBHOOK_SECRETS": str(tmp_path)},
            ServingRefusal.CONSOLE_CONFIGURATION,
        ),
        (
            {**enabled, "KORA_API_WEBHOOK_SECRETS": "relative"},
            ServingRefusal.CONSOLE_CONFIGURATION,
        ),
        (
            {**enabled, "KORA_API_WEBHOOK_SECRETS": str(tmp_path / "missing")},
            ServingRefusal.CONSOLE_CONFIGURATION,
        ),
        ({**enabled, "KORA_API_CONSOLE": "0"}, ServingRefusal.CONSOLE_CONFIGURATION),
        ({**default, "KORA_API_CONSOLE": ""}, ServingRefusal.CONSOLE_CONFIGURATION),
        (
            {
                **default,
                "KORA_API_CONSOLE": "1",
                "KORA_API_WEBHOOK_SECRETS": str(tmp_path),
            },
            ServingRefusal.TLS_CONFIGURATION,
        ),
        *[
            (
                {**default, "KORA_API_CONSOLE": "1", name: value},
                ServingRefusal.TLS_CONFIGURATION,
            )
            for name, value in tls.items()
        ],
        ({**enabled, "KORA_API_TLS_KEY_FILE": ""}, ServingRefusal.TLS_CONFIGURATION),
        (
            {**enabled, "KORA_API_HTTPS_ORIGIN": "https://localhost:8480"},
            ServingRefusal.TLS_CONFIGURATION,
        ),
        ({**enabled, "KORA_DATABASE_URL": ""}, ServingRefusal.WORKER_CONFIGURATION),
        (
            {**enabled, "KORA_API_HARNESS": "claude"},
            ServingRefusal.WORKER_CONFIGURATION,
        ),
        ({**enabled, "KORA_API_UNKNOWN": ""}, ServingRefusal.WORKER_CONFIGURATION),
    ]

    disabled = personal_console({**default, "KORA_API_CONSOLE": "0"}, port)
    for environment, expected in invalid:
        with pytest.raises(ServingFailure) as refused:
            personal_console(environment, port)
        assert refused.value.reason is expected
    with pytest.raises(ServingFailure) as mismatch:
        personal_console(enabled, port + 1)
    with pytest.raises(ServingFailure) as ephemeral:
        personal_console(enabled, 0)

    assert disabled is None
    assert mismatch.value.reason is ServingRefusal.TLS_CONFIGURATION
    assert ephemeral.value.reason is ServingRefusal.TLS_CONFIGURATION


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [False, True])
async def test_personal_http_console_uses_the_bound_loopback_port(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    explicit: bool,
) -> None:
    port = unused_loopback_port() if explicit else 0
    environment = {"KORA_PERSONAL_CODEX": "/unused"}
    if explicit:
        environment["KORA_API_CONSOLE"] = "1"
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    database = Database(settings, observe_sqlite_serving=True)
    try:
        service = PersonalService(
            database, storage_dir / "unused", clock, api_capture.diagnostics
        )
        profile = personal_console(environment, port)
        assert profile is not None
        console = InstalledConsole(profile.origin, ConsoleAssets(b"document", {}))
        server = ApiServer(
            service.application(preparer, console),
            port,
            api_capture.diagnostics.logger(COMPONENT),
            worker_startup=True,
            tls_context=profile.tls_context,
        )
        server.config.load()
        server.lifespan = server.config.lifespan_class(server.config)
        await server.startup()
        try:
            [listener] = server.servers
            [bound] = listener.sockets
            host, actual = bound.getsockname()
            origin = f"http://{host}:{actual}"
            other = f"127.0.0.1:{1 if actual != 1 else 2}"
            async with (
                KoraClient(origin, issued.cli_credential) as operator,
                httpx.AsyncClient(base_url=origin, trust_env=False) as browser,
            ):
                selection = SessionSelection(destination="session")
                spoofed = {
                    "host": other,
                    "authorization": "Bearer " + issued.cli_credential,
                }

                refused = await browser.post(
                    LOGIN_LINK_PATH, json=selection.model_dump(), headers=spoofed
                )
                with pytest.raises(ValueError, match="HTTPS"):
                    service.application(preparer, console, webhook_secrets=storage_dir)
                link = await operator.issue_console_login_link(selection)
                login = await browser.get(link, headers=REDEMPTION)
                current = await browser.get(CURRENT_SESSION, headers=SAME_ORIGIN)
                csrf = browser.cookies["kora_csrf"]
                headers = {"origin": origin, "x-csrf-token": csrf}
                wrong_port = await browser.delete(
                    LOGOUT, headers=headers | {"origin": "http://" + other}
                )
                logout = await browser.delete(LOGOUT, headers=headers)
                stale = await browser.get(CURRENT_SESSION, headers=SAME_ORIGIN)
                bearer = await operator.get_current_session()
        finally:
            await server.shutdown()
            await server.drain()
    finally:
        await database.close_sqlite_serving()

    assert profile.tls_context is None
    assert host == "127.0.0.1"
    assert actual > 0
    assert not explicit or actual == port
    assert refused.status_code == wrong_port.status_code == 403
    assert link.startswith(origin + LOGOUT + "/")
    assert login.status_code == 303
    assert login.headers["location"] == "/console/session"
    assert current.status_code == 200
    assert logout.status_code == 204
    assert not browser.cookies
    assert stale.status_code == 401
    assert bearer.document["items"] == [{"name": "default", "transcripts": True}]
    assert current.json()["owner"] == bearer.response.owner
    assert current.json()["items"] == bearer.document["items"]


@pytest.mark.parametrize(
    ("errno_value", "detail", "expected"),
    [
        (
            errno.ELOOP,
            "Too many levels of symbolic links",
            PersonalStartupRefusal.EXECUTABLE_SYMLINK,
        ),
        (
            errno.ENOENT,
            "No such file or directory",
            PersonalStartupRefusal.EXECUTABLE_MISSING,
        ),
        (
            errno.ENOTDIR,
            "Not a directory",
            PersonalStartupRefusal.EXECUTABLE_MISSING,
        ),
        (
            errno.EACCES,
            "Permission denied",
            PersonalStartupRefusal.EXECUTABLE_PERMISSION_DENIED,
        ),
        (
            errno.EPERM,
            "Operation not permitted",
            PersonalStartupRefusal.EXECUTABLE_PERMISSION_DENIED,
        ),
        (
            errno.EIO,
            "raw-os-detail-sentinel",
            PersonalStartupRefusal.OS_ERROR,
        ),
    ],
)
def test_personal_startup_classifies_executable_os_errors(
    errno_value: int, detail: str, expected: PersonalStartupRefusal
) -> None:
    error = OSError(errno_value, detail, "/private/codex")

    reason = classify_executable_error(error)

    assert reason is expected
    assert "/private/codex" not in reason.value
    assert detail not in reason.value


@pytest.mark.parametrize(
    "case",
    [
        "relative",
        "symlink",
        "dangling_symlink",
        "symlink_loop",
        "missing",
        "not_a_directory",
        "directory",
        "not_executable",
    ],
)
def test_personal_startup_distinguishes_executable_refusal_categories(
    tmp_path: Path, case: str
) -> None:
    private_root = tmp_path / "private-codex-sentinel"
    private_root.mkdir()
    real_binary = private_root / "codex-real"
    real_binary.write_bytes(b"binary")
    real_binary.chmod(0o755)
    expected: PersonalStartupRefusal | None
    if case == "relative":
        target = Path("relative/codex")
        expected = PersonalStartupRefusal.EXECUTABLE_RELATIVE
    elif case == "symlink":
        target = private_root / "codex-link"
        target.symlink_to(real_binary)
        expected = None
    elif case == "dangling_symlink":
        target = private_root / "codex-dangling"
        target.symlink_to(private_root / "absent-target")
        expected = PersonalStartupRefusal.EXECUTABLE_MISSING
    elif case == "symlink_loop":
        first = private_root / "loop-a"
        second = private_root / "loop-b"
        first.symlink_to(second)
        second.symlink_to(first)
        target = first / "codex"
        expected = PersonalStartupRefusal.EXECUTABLE_SYMLINK
    elif case == "missing":
        target = private_root / "missing-codex"
        expected = PersonalStartupRefusal.EXECUTABLE_MISSING
    elif case == "not_a_directory":
        target = real_binary / "codex"
        expected = PersonalStartupRefusal.EXECUTABLE_MISSING
    elif case == "directory":
        target = private_root / "codex-dir"
        target.mkdir()
        expected = PersonalStartupRefusal.EXECUTABLE_NOT_FILE
    else:
        target = private_root / "codex-non-exec"
        target.write_bytes(b"binary")
        target.chmod(0o644)
        expected = PersonalStartupRefusal.EXECUTABLE_PERMISSION_DENIED

    reason = executable_refusal(target)

    assert reason is expected


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("dangling_symlink", PersonalStartupRefusal.EXECUTABLE_MISSING),
        ("symlink_loop", PersonalStartupRefusal.EXECUTABLE_SYMLINK),
        ("missing", PersonalStartupRefusal.EXECUTABLE_MISSING),
        ("directory", PersonalStartupRefusal.EXECUTABLE_NOT_FILE),
        ("not_executable", PersonalStartupRefusal.EXECUTABLE_PERMISSION_DENIED),
        ("relative", PersonalStartupRefusal.EXECUTABLE_RELATIVE),
    ],
)
def test_serve_personal_emits_bounded_refusal_without_leaking_paths(
    tmp_path: Path,
    api_capture: Capture,
    capfd: pytest.CaptureFixture[str],
    preparer: DeploymentPreparer,
    case: str,
    expected: PersonalStartupRefusal,
) -> None:
    private_root = tmp_path / "private-path-sentinel"
    private_root.mkdir()
    real_binary = private_root / "codex-real"
    real_binary.write_bytes(b"binary")
    real_binary.chmod(0o755)
    if case == "dangling_symlink":
        executable = private_root / "codex-link"
        executable.symlink_to(private_root / "missing")
    elif case == "symlink_loop":
        first = private_root / "loop-a"
        second = private_root / "loop-b"
        first.symlink_to(second)
        second.symlink_to(first)
        executable = first / "codex"
    elif case == "missing":
        executable = private_root / "missing-codex"
    elif case == "directory":
        executable = private_root / "codex-dir"
        executable.mkdir()
    elif case == "not_executable":
        executable = private_root / "codex-non-exec"
        executable.write_bytes(b"binary")
        executable.chmod(0o644)
    else:
        executable = Path("relative/codex")
    expected_reason = (
        expected
        if sys.platform in ("darwin", "linux")
        else PersonalStartupRefusal.UNSUPPORTED_PLATFORM
    )
    expected_stderr = (
        (
            "kora: KORA_PERSONAL_CODEX contains a symlink loop. "
            "Use realpath and pass the resolved path to the executable.\n"
        )
        if sys.platform in ("darwin", "linux")
        and expected is PersonalStartupRefusal.EXECUTABLE_SYMLINK
        else ""
    )
    log = api_capture.diagnostics.logger(COMPONENT)

    code = serve_personal(
        executable,
        0,
        SystemClock(),
        api_capture.diagnostics,
        log,
        preparer,
        console_settings=None,
    )
    records = api_capture.finish()
    output = capfd.readouterr()
    encoded = json.dumps(records)
    standalone_events = [
        record
        for record in records
        if record["event"] == "standalone.personal_startup_refused"
    ]
    api_events = [
        record for record in records if record["event"] == "api.serving_refused"
    ]

    assert code == 78
    assert len(standalone_events) == 1
    assert standalone_events[0]["component"] == "standalone"
    assert standalone_events[0]["level"] == "ERROR"
    assert standalone_events[0]["reason"] == expected_reason.value
    assert standalone_events[0].get("hint") == (
        "Use realpath and pass the resolved path to the executable."
        if expected_stderr
        else None
    )
    assert len(api_events) == 1
    assert api_events[0]["reason"] == "worker_configuration"
    assert output.out == ""
    assert output.err == expected_stderr
    assert "private-path-sentinel" not in encoded
    assert str(tmp_path) not in encoded
    assert "Too many levels of symbolic links" not in encoded
    assert "No such file or directory" not in encoded
    assert "Permission denied" not in encoded


async def console_results(
    service: PersonalService,
    preparer: DeploymentPreparer,
    credential: str,
    runs: list[str],
) -> list[httpx.Response]:
    material = write_tls_material(service.root.parent)
    port = unused_loopback_port()
    environment = {**https_environment(material, port), "KORA_API_CONSOLE": "1"}
    profile = personal_console(environment, port)
    assert profile is not None
    assert profile.origin is not None
    tls, origin = profile.tls_context, profile.origin
    assert tls is not None
    console = InstalledConsole(origin, ConsoleAssets(b"document", {}))
    server = ApiServer(
        service.application(preparer, console),
        port,
        service.diagnostics.logger(COMPONENT),
        worker_startup=True,
        tls_context=tls,
    )
    server.config.load()
    server.lifespan = server.config.lifespan_class(server.config)
    trust = ssl.create_default_context(cafile=str(material.authority))
    await server.startup()
    try:
        async with (
            KoraClient(origin, credential, ca_bundle=material.authority) as operator,
            httpx.AsyncClient(
                base_url=origin, verify=trust, trust_env=False
            ) as browser,
        ):
            selection = LoginSelection(namespace="default", run_id=runs[0])
            link = await operator.issue_console_login_link(selection)
            path = f"/api/v1/namespaces/default/runs/{runs[0]}/result"
            anonymous = await browser.get("/console" + path, headers=SAME_ORIGIN)
            login = await browser.get(link, headers=REDEMPTION)
            canonical = await browser.get(path)
            foreign = await browser.get(
                "/console" + path, headers={"sec-fetch-site": "same-site"}
            )
            mixed = await browser.get(
                "/console" + path,
                headers=SAME_ORIGIN | {"authorization": "Bearer " + credential},
            )
            responses = [
                await browser.get(
                    f"/console/api/v1/namespaces/default/runs/{run}/result",
                    headers=SAME_ORIGIN,
                )
                for run in runs
            ]
    finally:
        await server.shutdown()
        await server.drain()

    assert anonymous.status_code == canonical.status_code == 401
    assert login.status_code == 303
    assert foreign.status_code == mixed.status_code == 403
    return responses


async def check_feedback_inputs(operator: KoraClient, version: str) -> None:
    identifiers = ["M1", "M2", "M3", "M4"]
    messages = dict.fromkeys(identifiers, "message")
    invalid_inputs = (
        OpaqueObject(),
        OpaqueObject({**messages, "M1": ""}),
        OpaqueObject({**messages, "M44": "unexpected"}),
    )
    oversized = OpaqueObject({**messages, "M1": "x" * 65536})
    refusals: list[ApiError] = []

    card = (await operator.get_launchable_graph("default", "feedback")).response
    for index, params in enumerate(invalid_inputs):
        with pytest.raises(ApiError) as refused:
            await operator.trigger(
                "default",
                "feedback",
                TriggerRequest(params=params, graph_version=version),
                f"invalid-{index}",
            )
        refusals.append(refused.value)
    with pytest.raises(ApiError) as too_large:
        await operator.trigger(
            "default",
            "feedback",
            TriggerRequest(params=oversized, graph_version=version),
            "over-limit",
        )
    runs = (await operator.list_runs("default", graph="feedback")).response

    assert card.graph_version_id == version
    assert card.params_schema == {
        "type": "object",
        "properties": {key: {"type": "string", "minLength": 1} for key in identifiers},
        "required": identifiers,
        "additionalProperties": False,
    }
    for error in refusals:
        assert (error.status, error.code) == (422, "API003")
    assert (too_large.value.status, too_large.value.code) == (422, "API003")
    oversized_error = too_large.value.body["error"]
    assert isinstance(oversized_error, dict)
    assert oversized_error["details"] == {
        "field_path": "params",
        "rule": "byte_limit",
        "expected": "at most 65536 bytes",
    }
    assert b"xxxxxxxx" not in too_large.value.content
    assert runs.items == ()


@pytest.mark.asyncio
async def test_personal_worker_publishes_only_complete_schema_valid_turns(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    database = Database(settings, observe_sqlite_serving=True)
    compiled = await compile_json(Path("examples/feedback/graph.py").resolve())
    ir = ObjectReader(compiled.stdout.decode(), allow_whitespace=True).object()
    deploy = DeployRequest(graph="feedback", ir=OpaqueObject(ir), resources=())
    delivered = asyncio.Event()
    observed: list[JsonObject] = []
    valid = {"M1": "delivery", "M2": "billing", "M3": "delivery", "M4": "billing"}
    inverse = {
        key: "delivery" if value == "billing" else "billing"
        for key, value in valid.items()
    }
    turns: tuple[tuple[str, dict[str, str], str | None, str | None], ...] = (
        ("complete", valid, None, None),
        ("complete", inverse, None, None),
        ("complete", {**valid, "M4": "unrecognized"}, None, "artifact_invalid"),
        ("interrupted", valid, None, "harness_error"),
        ("complete", {}, "usageLimitExceeded", "provider_limited"),
        ("complete", {}, "rateLimitExceeded", "provider_limited"),
        ("complete", {}, "unauthorized", "config_error"),
        ("complete", {}, "serverOverloaded", "harness_error"),
    )
    inputs = [
        {"M1": f"order {i} {{% raw %}}", "M2": "refund", "M3": "late", "M4": "fee"}
        for i in range(len(turns))
    ]

    async def recorded_turn(
        *,
        executable: Path,
        prompt: str,
        output_schema: JsonObject,
        sink: EventSink,
        deadline: float,
        stop: asyncio.Event,
        closure: PersonalClosure | None = None,
        worktree: AgentWorkspace | None = None,
        options: HarnessOptions = DEFAULT_OPTIONS,
        search_path: str = "/usr/bin:/bin",
    ) -> ChatGPTTurn:
        assert worktree is None
        index = len(observed)
        data = ObjectReader(
            prompt.split("Input data (JSON)\n")[1], allow_whitespace=True
        ).object()
        observed.append(data)
        root = storage_dir / f"turn-{index}"
        root.mkdir(mode=0o700)
        home, workspace = root / "home", root / "workspace"
        home.mkdir()
        mode, answer, code, _ = turns[index]
        gate = server(
            root,
            home,
            workspace,
            mode,
            prompt=prompt,
            schema=output_schema,
            answer=json.dumps(answer),
            error_code=code,
        )
        return await run_gated_chatgpt_turn(
            gate,
            home=home,
            workspace=AgentWorkspace(workspace, (), (), "/usr/bin:/bin", False),
            scratch=root / "scratch",
            prompt=prompt,
            output_schema=output_schema,
            sink=sink,
            deadline=deadline,
            stop=stop,
            closure=closure,
        )

    class RecordedWorker(PersonalWorker):
        turn = staticmethod(recorded_turn)

        async def execute(self, client: PersonalClient, claim: WorkerClaim) -> None:
            await super().execute(client, claim)
            delivered.set()

    class RecordedService(PersonalService):
        worker_type = RecordedWorker

        def process_identity(self) -> IdentityObservation:
            actual = super().process_identity()
            assert actual.process is not None
            leader = actual.process.identity.model_copy(update={"leads_group": True})
            return replace(actual, process=replace(actual.process, identity=leader))

    service = RecordedService(
        database,
        storage_dir / "unused",
        clock,
        api_capture.diagnostics,
    )
    app = service.application(preparer)
    runs: list[str] = []
    results: list[JsonObject] = []
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as operator,
        ):
            await service.recover()
            version = (
                await operator.deploy("default", deploy)
            ).response.graph_version_id
            await check_feedback_inputs(operator, version)
            unsupported = deepcopy(ir)
            graph = unsupported["graph"]
            assert isinstance(graph, dict)
            nodes = graph["nodes"]
            assert isinstance(nodes, dict)
            triage = nodes["triage"]
            assert isinstance(triage, dict)
            config = triage["config"]
            assert isinstance(config, dict)
            invalid_configs: tuple[JsonObject, ...] = (
                {"output_schema": {"type": "number"}},
                {"prompt": "{{ data }}"},
                {"model": "--invalid-option"},
            )
            for invalid_config in invalid_configs:
                triage["config"] = {**config, **invalid_config}
                with pytest.raises(ApiError) as invalid:
                    await operator.deploy(
                        "default",
                        DeployRequest(
                            graph="feedback", ir=OpaqueObject(unsupported), resources=()
                        ),
                    )
                assert invalid.value.status == 422
            triage["config"] = config
            triage["limits"] = {"timeout": "1s"}
            with pytest.raises(ApiError) as deadline:
                await operator.deploy(
                    "default",
                    DeployRequest(
                        graph="feedback", ir=OpaqueObject(unsupported), resources=()
                    ),
                )
            assert deadline.value.status == 422

            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(service.run())
                try:
                    for i, params in enumerate(inputs):
                        delivered.clear()
                        start = await operator.trigger(
                            "default",
                            "feedback",
                            TriggerRequest(
                                params=OpaqueObject(params), graph_version=version
                            ),
                            f"run-{i}",
                        )
                        accepted = start.response
                        assert isinstance(accepted, AcceptedRun)
                        runs.append(accepted.run_id)
                        await asyncio.wait_for(delivered.wait(), 40)
                finally:
                    service.stop()
            for run in runs[:2]:
                results.append((await operator.get_run_result("default", run)).document)
            for run, (_, _, _, expected) in zip(runs[2:], turns[2:], strict=True):
                with pytest.raises(ApiError) as failed:
                    await operator.get_run_result("default", run)
                history = await operator.list_run_events("default", run)
                errors = [
                    item
                    for item in history.response.items
                    if item.kind.endswith(".failed")
                ]

                assert failed.value.status == 409
                assert [item.kind for item in errors] == [
                    "run.failed",
                    "node.failed",
                    "attempt.failed",
                ]
                assert [item.reason for item in errors] == [expected] * 3
                assert CANARY not in json.dumps(history.document)
            async with database.read_transaction() as connection:
                statuses = (
                    (
                        await connection.execute(
                            select(attempt.c.status).order_by(attempt.c.id)
                        )
                    )
                    .scalars()
                    .all()
                )
                outputs = await connection.scalar(
                    select(func.count()).select_from(artifact_version)
                )
                usage = await connection.scalar(
                    select(func.count()).select_from(usage_record)
                )
        browser = await console_results(service, preparer, issued.cli_credential, runs)
    finally:
        await database.close_sqlite_serving()

    assert observed == inputs
    assert statuses == ["succeeded", "succeeded"] + ["failed"] * len(turns[2:])
    assert outputs == 4
    assert usage == len(inputs)
    assert [result["run_id"] for result in results] == runs[:2]
    assert [result["output"] for result in results] == [valid, inverse]
    assert [response.status_code for response in browser] == [200, 200] + [409] * len(
        turns[2:]
    )
    assert [response.json() for response in browser[:2]] == results
    assert all(result["graph_version_id"] == version for result in results)
