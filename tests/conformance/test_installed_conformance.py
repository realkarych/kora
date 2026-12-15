import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
from collections import deque
from contextlib import AsyncExitStack, ExitStack, closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Never

import pytest

from kora.cli.conformance import CommandResult
from kora.conformance.controllers import duration_ns
from kora.conformance.io_helper import InstalledIOHelperLauncher, read_journal
from kora.conformance.journal import JournalEntry, JournalSnapshot
from kora.conformance.lifetime import ParentLifetime
from kora.conformance.result import ChildInput, ChildResult, InputFiles
from kora.conformance.transport import LifetimeEndpoint
from kora.ir.json import JsonObject
from kora.plugins.runtime.local.services import service_cgroup
from kora.protocols.lifetime import (
    CleanupOutcome,
    CleanupReference,
    ClosureReport,
    EnvironmentVariable,
    OriginalOutcome,
    ProcessDomain,
    ProcessLaunch,
    ProcessOutput,
    ReservationRequest,
    ResourceKind,
    ResourceState,
    TemporaryTreeRegistration,
    TemporaryTreeRequest,
    new_operation_id,
)
from kora.protocols.metadata import ProtocolName
from kora.protocols.time import SystemClock
from kora.runner.channels import (
    BoundedChannel,
    ChannelError,
    ChannelFailure,
    cancel_task,
)
from kora.runner.filesystem import DirectoryAnchor, DirectoryIdentity, FilesystemError
from kora.runner.identity import NativeIdentityReader
from tests.conformance.test_lifetime_cleanup_controls import dispose_test_owner
from tests.fixtures.provider_tooling.src.kora_tooling_fixture.clock import ProbeClock
from tests.support.configured_conformance import (
    JournalObservation,
    installed_conformance_state,
    installed_state_root_identity,
    observe_final_removal,
    observe_installed_journal,
    vcs_configuration,
)
from tests.support.configured_conformance import (
    installed_conformance as installed_conformance,
)
from tests.support.provider_tooling import REPOSITORY, InstalledTooling


@pytest.mark.parametrize("mode", ["idle", "delayed_teardown", "bootstrap"])
def test_command_waits_for_ready_execution_and_late_teardown(
    installed_conformance: InstalledTooling, tmp_path: Path, mode: str
) -> None:
    home = tmp_path / "home"
    home.mkdir(mode=0o700)

    process = subprocess.run(
        [
            str(installed_conformance.python),
            "-I",
            str(Path(__file__).with_name("command_barrier_probe.py")),
            str(home),
            mode,
            str(installed_conformance.outside.parent),
        ],
        env={"PATH": os.defpath},
        cwd=installed_conformance.outside,
        capture_output=True,
        check=False,
        timeout=30,
    )

    assert process.returncode == 0, process.stderr
    report = CommandResult.model_validate_json(process.stdout)
    assert report.outcome is (
        OriginalOutcome.COMPLETE if mode == "idle" else OriginalOutcome.FAILED
    )
    assert report.cleanup is not None
    assert report.cleanup.state is CleanupOutcome.CLOSED
    assert not list(home.rglob("journal"))
    assert b"private-barrier-value" not in process.stdout + process.stderr


def test_rejected_secrets_bundle_closes_when_helper_reaps_lag(
    installed_conformance: InstalledTooling, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    home.mkdir(mode=0o700)

    process = subprocess.run(
        [
            str(installed_conformance.python),
            "-I",
            str(Path(__file__).with_name("command_reap_probe.py")),
            str(home),
        ],
        env={"PATH": os.defpath},
        cwd=installed_conformance.outside,
        capture_output=True,
        check=False,
        timeout=30,
    )

    assert process.returncode == 0, process.stderr
    probe = json.loads(process.stdout)
    report = CommandResult.model_validate_json(json.dumps(probe["result"]))
    assert report.outcome is OriginalOutcome.FAILED
    assert report.reason == "refused"
    assert report.cleanup is not None
    assert report.cleanup.state is CleanupOutcome.CLOSED
    assert probe["deferred"] == probe["starts"] > 1
    assert probe["held"] == 0
    assert probe["retained_helpers"] == 0
    assert not list(home.rglob("journal"))
    assert b"private-reap-value" not in process.stdout + process.stderr


@dataclass(frozen=True)
class Outcome:
    result: ChildResult
    closure: ClosureReport
    events: bytes
    raw_bytes: int
    returncode: int | None
    phase_bytes: tuple[int, ...]


async def drained(endpoint: socket.socket) -> bytes:
    data = bytearray()
    try:
        while chunk := await asyncio.get_running_loop().sock_recv(endpoint, 16384):
            data.extend(chunk)
            assert len(data) <= 1048576
        return bytes(data)
    finally:
        endpoint.close()


async def installed_run(
    installed: InstalledTooling,
    mode: str = "normal",
    *,
    configuration: JsonObject | None = None,
    plugin: str = "fixtures_configured",
    protocol: ProtocolName = ProtocolName.SECRETS,
    feedback_phases: bytes = b"",
    stop_on_feedback: bool = False,
    entrypoint: str = "kora.conformance.child",
    files: InputFiles | None = None,
    cleanup_on_system_time: bool = True,
) -> Outcome:
    with TemporaryDirectory(prefix="kora-invoke-", dir="/tmp") as temporary:
        base = Path(temporary).resolve()
        clock = ProbeClock()
        owner = ParentLifetime(
            clock=clock,
            launcher=InstalledIOHelperLauncher(home=base, state_home=base / "state"),
        )
        tasks: list[asyncio.Task[object]] = []
        try:
            async with AsyncExitStack() as resources:
                preparation = await resources.enter_async_context(
                    asyncio.timeout(owner.limits.acquisition_seconds)
                )
                await owner.ready()
                listeners: list[socket.socket] = []
                for name in ("result", "events", "lifetime", "feedback"):
                    listener = resources.enter_context(
                        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    )
                    listener.bind(str(base / name))
                    listener.listen(1)
                    listener.setblocking(False)
                    listeners.append(listener)
                tree = await owner.reserve(
                    ReservationRequest(
                        operation_id=new_operation_id(),
                        kind=ResourceKind.TEMPORARY_TREE,
                    )
                )
                acquired_tree = await owner.acquire(
                    tree.token, new_operation_id(), TemporaryTreeRequest()
                )
                await owner.acknowledge(
                    tree.token, acquired_tree.operation_id, acquired_tree.revision
                )
                startup = owner.records[tree.token.resource_id].directory
                assert startup is not None
                for name, payload in (
                    ("conftest.py", b'raise RuntimeError("ambient-conftest-loaded")\n'),
                    (
                        "pytest.ini",
                        b"[pytest]\naddopts = --ambient-option-must-not-load\n",
                    ),
                ):
                    descriptor = os.open(
                        name,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                        0o600,
                        dir_fd=startup.descriptor,
                    )
                    try:
                        assert os.write(descriptor, payload) == len(payload)
                    finally:
                        os.close(descriptor)
                child = await owner.reserve(
                    ReservationRequest(
                        operation_id=new_operation_id(),
                        kind=ResourceKind.PROCESS_DOMAIN,
                        parent_resource_id=tree.token.resource_id,
                    )
                )
                environment = {
                    "HOME": str(base),
                    "PATH": os.environ["PATH"],
                    "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                    "KORA_FIXTURE_MODE": mode,
                    "KORA_FIXTURE_FEEDBACK": str(base / "feedback"),
                }
                acquired = await owner.acquire(
                    child.token,
                    new_operation_id(),
                    ProcessLaunch(
                        executable=str(installed.python),
                        argv=(
                            str(installed.python),
                            "-I",
                            "-W",
                            "error",
                            "-m",
                            entrypoint,
                            *(
                                str(base / name)
                                for name in ("result", "events", "lifetime")
                            ),
                        ),
                        environment=tuple(
                            EnvironmentVariable(name=k, value=v)
                            for k, v in environment.items()
                        ),
                        working_directory_resource_id=tree.token.resource_id,
                        stdin=None,
                        stdout=ProcessOutput.CAPTURE,
                        stderr=ProcessOutput.CAPTURE,
                        domain=ProcessDomain.INVOCATION,
                    ),
                )
                await owner.acknowledge(
                    child.token, acquired.operation_id, acquired.revision
                )
                preparation.reschedule(None)
                process = owner.records[child.token.resource_id].process
                assert process is not None
                loop = asyncio.get_running_loop()

                async def lifetime() -> ClosureReport:
                    endpoint, _ = await loop.sock_accept(listeners[2])
                    return await LifetimeEndpoint(
                        owner, child.token.resource_id, endpoint
                    ).run()

                async def events() -> bytes:
                    endpoint, _ = await loop.sock_accept(listeners[1])
                    return await drained(endpoint)

                async def cleanup_time() -> None:
                    await owner.closure_started.wait()
                    clock.use_system_time()

                feedback_origin = SystemClock().monotonic_ns()
                feedback_progress: deque[tuple[str, int]] = deque(maxlen=6)

                def mark_feedback(stage: str) -> None:
                    if stop_on_feedback:
                        feedback_progress.append(
                            (stage, SystemClock().monotonic_ns() - feedback_origin)
                        )

                async def feedback() -> tuple[int, ...]:
                    observed: list[int] = []
                    for phase in feedback_phases:
                        endpoint: socket.socket | None = None
                        stage = "accept"
                        try:
                            endpoint, _ = await loop.sock_accept(listeners[3])
                            mark_feedback("accepted")
                            stage = "receive"
                            assert await loop.sock_recv(endpoint, 1) == bytes([phase])
                            mark_feedback("received")
                            observed.append(process.capture_bytes)
                            stage = "acknowledge"
                            await loop.sock_sendall(endpoint, b"a")
                            mark_feedback("acknowledged")
                            if stop_on_feedback:
                                invocation = owner.mutations.directory
                                assert invocation is not None
                                live_cases = [
                                    record
                                    for key, record in owner.records.items()
                                    if key != tree.token.resource_id
                                    and record.directory is not None
                                    and not record.directory.closed
                                ]
                                assert len(live_cases) == 1
                                case = live_cases[0]
                                assert case.entry.resource_id in os.listdir(
                                    invocation.descriptor
                                )
                                assert process.observe().live_members
                                stage = "close"
                                mark_feedback("close_requested")
                                owner.request_close(None)
                                clock.advance(
                                    duration_ns(owner.limits.cooperative_seconds) + 1
                                )
                                closure = await owner.close(None)
                                mark_feedback("close_reported")
                                assert closure.state is CleanupOutcome.CLOSED
                                assert process.closed
                                assert process.returncode is not None
                                assert invocation.closed
                                assert owner.inventory().retained_trees == 0
                        except asyncio.CancelledError as failure:
                            if stop_on_feedback:
                                control = owner.invocation_cleanup
                                dependencies = owner.recovery_dependencies()[:16]
                                failure.add_note(
                                    repr(
                                        {
                                            "feedback_stage": stage,
                                            "real_offsets_ns": tuple(feedback_progress),
                                            "decision_clock_ns": clock.monotonic_ns(),
                                            "decision_close_deadlines_ns": (
                                                control.start,
                                                control.cooperative,
                                                control.term,
                                                control.final,
                                            ),
                                            "closure_ready": control.result.done(),
                                            "inventory": owner.inventory(),
                                            "owned_frames": tuple(
                                                (
                                                    frame.f_code.co_name[:64],
                                                    frame.f_lineno,
                                                )
                                                for task in dependencies
                                                if isinstance(task, asyncio.Task)
                                                for frame in task.get_stack(limit=1)
                                            ),
                                        }
                                    )
                                )
                            raise
                        finally:
                            if endpoint is not None:
                                endpoint.close()
                    return tuple(observed)

                serving = asyncio.create_task(lifetime())
                reading = asyncio.create_task(events())
                observing = asyncio.create_task(feedback())
                tasks.extend((serving, reading, observing))
                if cleanup_on_system_time:
                    tasks.append(asyncio.create_task(cleanup_time()))
                endpoint, _ = await asyncio.wait_for(loop.sock_accept(listeners[0]), 30)
                channel = BoundedChannel(endpoint, SystemClock())
                try:
                    deadline = SystemClock().monotonic_ns() + 30_000_000_000
                    if protocol is ProtocolName.VCS and configuration is None:
                        state = (
                            base / "Library" / "Application Support"
                            if sys.platform == "darwin"
                            else base / "state"
                        )
                        root = (
                            state
                            / "kora"
                            / "conformance"
                            / owner.invocation_id
                            / tree.token.resource_id
                            / "vcs"
                        )
                        configuration = vcs_configuration(root)
                    request = ChildInput(
                        protocol=protocol,
                        name="configured",
                        fixtures="kora_tooling_fixture." + plugin,
                        files=files,
                    )
                    await channel.write_record(
                        request.model_dump_json().encode(), deadline
                    )
                    await channel.write_record(
                        json.dumps(
                            {"value": "private-secret-value"}
                            if configuration is None
                            else configuration
                        ).encode(),
                        deadline,
                    )
                    await channel.write_record(
                        b'{"value":"conflicting-fixture-value"}', deadline
                    )
                    if stop_on_feedback:
                        mark_feedback("inputs_sent")
                        await asyncio.wait_for(observing, 20)
                    result = ChildResult.model_validate_json(
                        await channel.read_record(deadline, 4096)
                    )
                    if result.phase == "ready":
                        assert result.expected > 0
                        readable = asyncio.create_task(channel.wait_readable())
                        tasks.append(readable)
                        await asyncio.wait(
                            (readable, serving, owner.invocation_cleanup.result),
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if not readable.done():
                            raise ChannelError(ChannelFailure.CLOSED)
                        readable.result()
                        deadline = SystemClock().monotonic_ns() + 30_000_000_000
                        result = ChildResult.model_validate_json(
                            await channel.read_record(deadline, 4096)
                        )
                    if result.phase == "storage":
                        invocation = owner.mutations.directory
                        assert invocation is not None
                        retained = [
                            record
                            for key, record in owner.records.items()
                            if key != tree.token.resource_id
                            and record.directory is not None
                            and not record.directory.closed
                        ]
                        assert len(retained) == 1
                        case = retained[0]
                        assert case.entry.resource_id in os.listdir(
                            invocation.descriptor
                        )
                        assert process.observe().live_members
                        if mode == "preexisting":
                            directory = case.directory
                            assert directory is not None
                            descriptor = os.open(
                                "store/borrowed",
                                os.O_RDONLY | os.O_NOFOLLOW,
                                dir_fd=directory.descriptor,
                            )
                            try:
                                assert os.read(descriptor, 128) == (
                                    b"preserve-before-parent-stop"
                                )
                            finally:
                                os.close(descriptor)
                        owner.request_close(None)
                        clock.advance(duration_ns(owner.limits.cooperative_seconds) + 1)
                finally:
                    channel.close()
                event_bytes = await asyncio.wait_for(reading, 5)
                phase_bytes = await asyncio.wait_for(observing, 5)
                closure = await asyncio.wait_for(owner.close(None), 20)
                raw_bytes = process.capture_bytes
                assert process.closed
                assert owner.inventory().retained_processes == 0
                assert not owner.mutations.helpers
                return Outcome(
                    result,
                    closure,
                    event_bytes,
                    raw_bytes,
                    process.returncode,
                    phase_bytes,
                )
        finally:
            try:
                await dispose_test_owner(owner, clock)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                results = await asyncio.gather(*tasks, return_exceptions=True)
                failures = [
                    result
                    for result in results
                    if isinstance(result, BaseException)
                    and not isinstance(result, asyncio.CancelledError)
                ]
                if failures:
                    raise BaseExceptionGroup("installed harness tasks failed", failures)


@pytest.mark.asyncio
async def test_installed_conformance_stops_teardown_without_a_result(
    installed_conformance: InstalledTooling,
) -> None:
    with TemporaryDirectory(prefix="kora-teardown-", dir="/tmp") as temporary:
        root = Path(temporary).resolve()
        feedback = root / "feedback"
        data = root / "data.json"
        config = root / "config.json"
        config.write_text(json.dumps({"value": "private-secret-value"}))
        data.write_text(
            json.dumps({"mode": "delayed_teardown", "feedback": str(feedback)})
        )
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(feedback))
            listener.listen(1)
            listener.setblocking(False)
            operation = asyncio.create_task(
                installed_run(
                    installed_conformance,
                    plugin="fixtures_command",
                    files=InputFiles(configuration=str(config), fixture_data=str(data)),
                )
            )
            try:
                loop = asyncio.get_running_loop()
                endpoint, _ = await asyncio.wait_for(loop.sock_accept(listener), 30)
                with endpoint:
                    barrier = await asyncio.wait_for(loop.sock_recv(endpoint, 32), 30)
                    assert barrier == b"teardown"

                    with pytest.raises(ChannelError):
                        await asyncio.wait_for(asyncio.shield(operation), 20)

                    assert await asyncio.wait_for(loop.sock_recv(endpoint, 1), 5) == b""
                    assert operation.done()
            finally:
                operation.cancel()
                await asyncio.gather(operation, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["setup", "exercise", "teardown"])
@pytest.mark.parametrize("kind", ["skip", "xfail"])
async def test_installed_conformance_requires_fixture_teardown(
    installed_conformance: InstalledTooling,
    phase: str,
    kind: str,
) -> None:
    mode = f"{phase}_{kind}"

    outcome = await installed_run(
        installed_conformance, mode, plugin="fixtures_adverse"
    )

    assert not outcome.result.accepted
    assert outcome.returncode != 0
    assert outcome.closure.state is CleanupOutcome.CLOSED
    assert not outcome.result.report_accepted
    if phase == "teardown":
        assert outcome.result.completed == outcome.result.expected == 10
        assert outcome.result.pytest_status == 0
        assert outcome.result.wrapper_closed
    assert b"private-secret-value" not in outcome.events
    assert "private-secret-value" not in outcome.result.model_dump_json()


@pytest.mark.asyncio
async def test_installed_conformance_owns_storage_cases(
    installed_conformance: InstalledTooling,
) -> None:
    configuration: JsonObject = {"root": "other-store", "limits": {"version": 1}}

    outcome = await installed_run(
        installed_conformance,
        configuration=configuration,
        protocol=ProtocolName.ARTIFACT_STORAGE,
        plugin="fixtures_storage",
    )

    assert outcome.result.accepted, outcome
    assert outcome.result.completed == 18
    assert outcome.closure.state is CleanupOutcome.CLOSED


@pytest.mark.asyncio
@pytest.mark.parametrize("receiver", ["destinations", "sources", "heads"])
async def test_installed_vcs_rejects_alternate_executor_receivers(
    installed_conformance: InstalledTooling,
    receiver: str,
) -> None:
    mode = "decoy_" + receiver

    outcome = await installed_run(
        installed_conformance, mode, protocol=ProtocolName.VCS, plugin="fixtures_vcs"
    )

    assert not outcome.result.accepted
    assert outcome.result.completed == 5
    assert outcome.returncode != 0
    assert outcome.closure.state is CleanupOutcome.CLOSED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["setup", "bind", "construct", "cleanup", "teardown", "echo"]
)
async def test_installed_conformance_preserves_ordinary_failure_controls(
    installed_conformance: InstalledTooling,
    mode: str,
) -> None:
    installed = installed_conformance

    outcome = await installed_run(installed, mode)

    assert not outcome.result.accepted
    assert outcome.returncode != 0
    assert outcome.closure.state is CleanupOutcome.CLOSED
    assert "private-" not in outcome.result.model_dump_json()
    if mode == "teardown":
        assert outcome.result.completed == 10
        assert outcome.result.pytest_status == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["generic", "selected", "adapter"])
async def test_installed_conformance_rejects_fixture_replacement(
    installed_conformance: InstalledTooling,
    mode: str,
) -> None:
    installed = installed_conformance

    outcome = await installed_run(installed, mode, plugin="fixtures_replaced")

    assert not outcome.result.accepted
    assert outcome.result.completed == 0
    assert outcome.returncode != 0
    assert outcome.closure.state is CleanupOutcome.CLOSED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "configuration",
    [pytest.param({"value": "private-invalid", "extra": True}, id="extra_property")],
)
async def test_installed_conformance_rejects_invalid_input_before_fixtures(
    installed_conformance: InstalledTooling,
    configuration: JsonObject,
) -> None:
    installed = installed_conformance

    outcome = await installed_run(
        installed,
        configuration=configuration,
        plugin="fixture_module_must_not_be_loaded",
    )

    assert outcome.result.phase == "bootstrap"
    assert not outcome.result.accepted
    assert outcome.returncode != 0
    assert outcome.closure.state is CleanupOutcome.CLOSED
    assert b"private-invalid" not in outcome.events


@pytest.mark.asyncio
async def test_installed_conformance_drains_each_fixture_phase(
    installed_conformance: InstalledTooling,
) -> None:
    marker = b"private-installed-output-marker"

    outcome = await installed_run(
        installed_conformance, plugin="fixtures_noisy", feedback_phases=b"sct"
    )

    assert outcome.result.accepted, outcome
    assert len(outcome.phase_bytes) == 3
    assert outcome.phase_bytes[0] > 2 * len(marker) * 65536
    assert outcome.phase_bytes[1] > outcome.phase_bytes[0] + len(marker) * 65536
    assert outcome.phase_bytes[2] > outcome.phase_bytes[1] + 2 * len(marker) * 65536
    assert outcome.closure.state is CleanupOutcome.CLOSED
    assert marker not in outcome.events
    assert marker.decode() not in outcome.result.model_dump_json()


@pytest.mark.asyncio
async def test_installed_conformance_refuses_warning(
    installed_conformance: InstalledTooling,
) -> None:
    installed = installed_conformance

    outcome = await installed_run(installed, "warning", plugin="fixtures_noisy")

    assert not outcome.result.accepted
    assert outcome.returncode != 0
    assert outcome.closure.state is CleanupOutcome.CLOSED
    assert b"private-installed-warning-marker" not in outcome.events


@pytest.mark.asyncio
@pytest.mark.parametrize("root", ["/", "../borrowed"])
async def test_installed_storage_refuses_unowned_roots(
    installed_conformance: InstalledTooling, root: str
) -> None:
    configuration: JsonObject = {"root": root, "limits": {"version": 1}}

    outcome = await installed_run(
        installed_conformance,
        protocol=ProtocolName.ARTIFACT_STORAGE,
        plugin="fixtures_storage",
        configuration=configuration,
        cleanup_on_system_time=False,
    )

    assert outcome.result.phase == "storage"
    assert outcome.result.completed == 0
    assert not outcome.result.accepted
    assert outcome.closure.state is CleanupOutcome.CLOSED
    assert outcome.returncode != 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "plugin", "completed"),
    [
        ("exercise", "fixtures_storage", 4),
        ("factory", "fixtures_replaced", 0),
        ("preexisting", "fixtures_storage", 0),
    ],
)
async def test_installed_storage_retains_failure_until_parent_stop(
    installed_conformance: InstalledTooling, mode: str, plugin: str, completed: int
) -> None:
    configuration: JsonObject = {"root": "store", "limits": {"version": 1}}

    outcome = await installed_run(
        installed_conformance,
        mode,
        protocol=ProtocolName.ARTIFACT_STORAGE,
        plugin=plugin,
        configuration=configuration,
        cleanup_on_system_time=False,
    )

    assert outcome.result.phase == "storage"
    assert outcome.result.completed == completed
    assert not outcome.result.accepted
    assert outcome.closure.state is CleanupOutcome.CLOSED
    assert outcome.returncode != 0


@pytest.mark.asyncio
async def test_installed_storage_stops_blocked_native_work_before_tree_release(
    installed_conformance: InstalledTooling,
) -> None:
    configuration: JsonObject = {"root": "store", "limits": {"version": 1}}

    with pytest.raises(ChannelError):
        await installed_run(
            installed_conformance,
            "blocked",
            protocol=ProtocolName.ARTIFACT_STORAGE,
            plugin="fixtures_storage",
            configuration=configuration,
            feedback_phases=b"b",
            stop_on_feedback=True,
            cleanup_on_system_time=False,
        )


@pytest.mark.parametrize(
    "mode",
    [
        "outside_link",
        "substitution",
        "auxiliary",
        "partial_links",
        "partial_substitution",
    ],
)
def test_installed_fixture_preserves_unowned_or_unsettled_store(
    installed_conformance: InstalledTooling, mode: str, tmp_path: Path
) -> None:
    command = [
        str(installed_conformance.python),
        "-I",
        "-W",
        "error",
        "-m",
        "kora_tooling_fixture.disposal_checks",
        mode,
    ]

    result = subprocess.run(
        command,
        cwd=tmp_path,
        capture_output=True,
        check=False,
        timeout=10,
    )

    assert result.returncode == 0, result.stderr.decode(errors="replace")


@pytest.mark.asyncio
async def test_installed_vcs_retains_root_until_cancelled_native_work_finishes(
    installed_conformance: InstalledTooling,
) -> None:
    installed = installed_conformance

    outcome = await installed_run(
        installed,
        "cancel_native",
        protocol=ProtocolName.VCS,
        plugin="fixtures_vcs",
        feedback_phases=b"n",
    )

    assert not outcome.result.accepted
    assert outcome.result.completed == 4
    assert outcome.closure.state is CleanupOutcome.CLOSED
    assert outcome.returncode != 0
    assert len(outcome.phase_bytes) == 1


@pytest.mark.asyncio
async def test_installed_storage_preserves_parent_stop_after_report_channel_failure(
    installed_conformance: InstalledTooling,
) -> None:
    configuration: JsonObject = {"root": "store", "limits": {"version": 1}}

    with pytest.raises(ChannelError):
        await installed_run(
            installed_conformance,
            "exercise",
            protocol=ProtocolName.ARTIFACT_STORAGE,
            plugin="fixtures_storage",
            configuration=configuration,
            feedback_phases=b"r",
            stop_on_feedback=True,
            entrypoint="kora_tooling_fixture.broken_report",
            cleanup_on_system_time=False,
        )


@pytest.mark.asyncio
async def test_installed_conformance_keeps_imports_isolated(
    installed_conformance: InstalledTooling,
) -> None:
    installed = installed_conformance

    outcome = await installed_run(installed, "isolated")

    assert outcome.result.accepted, outcome
    assert outcome.closure.state is CleanupOutcome.CLOSED
    assert outcome.returncode == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["valid", "invalid", "large", "fifo", "missing"])
async def test_installed_conformance_reads_only_bounded_regular_input_files(
    installed_conformance: InstalledTooling, tmp_path: Path, content: str
) -> None:
    path = tmp_path / "private-input"
    if content == "fifo":
        os.mkfifo(path, 0o600)
    elif content != "missing":
        path.write_bytes(
            b'{"value":"file-authoritative-value"}'
            if content == "valid"
            else b"x" * 1048577
            if content == "large"
            else b'{"value":'
        )
    files = InputFiles(configuration=str(path))

    outcome = await installed_run(installed_conformance, files=files)

    assert outcome.result.accepted is (content == "valid")
    assert outcome.closure.state is CleanupOutcome.CLOSED
    assert outcome.returncode == (0 if content == "valid" else 1)
    assert b"file-authoritative-value" not in outcome.events
    assert str(path) not in outcome.result.model_dump_json()


async def drain_launching_output(
    communication: asyncio.Task[tuple[bytes, bytes]],
    transport: asyncio.SubprocessTransport,
    original_failure: BaseException | None,
) -> None:
    try:
        _, pending = await asyncio.wait((communication,), timeout=10)
    finally:
        if not communication.done():
            transport.close()
            communication.cancel()
            _, unfinished = await asyncio.wait((communication,), timeout=10)
            if unfinished:
                raise AssertionError(
                    "Installed conformance output reader outlived its closed pipes"
                )
    if pending:
        message = "Installed conformance output pipes remained open 10 s past teardown"
        if original_failure is not None:
            original_failure.add_note(message)
        else:
            raise AssertionError(message)
    else:
        await asyncio.shield(communication)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ending", ["timeout", "timeout_after_failure", "cancelled_during_drain"]
)
async def test_launching_drain_closes_inherited_pipes(
    ending: str,
) -> None:
    loop = asyncio.get_running_loop()
    exited = asyncio.Event()
    original_failure = ValueError("original failure")

    class ExitProtocol(asyncio.subprocess.SubprocessStreamProtocol):
        def process_exited(self) -> None:
            super().process_exited()
            exited.set()

    release_reader, release_writer = os.pipe()
    with (
        os.fdopen(release_reader, "rb") as release_input,
        os.fdopen(release_writer, "wb"),
    ):
        transport, protocol = await loop.subprocess_exec(
            lambda: ExitProtocol(limit=65536, loop=loop),
            sys.executable,
            "-c",
            "import os, sys; "
            "pid = os.fork(); "
            "os.read(int(sys.argv[1]), 1) if pid == 0 else None; "
            "os._exit(0)",
            str(release_input.fileno()),
            pass_fds=(release_input.fileno(),),
            stdin=None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        process = asyncio.subprocess.Process(transport, protocol, loop)
        communication = asyncio.create_task(process.communicate())
        readers = tuple(transport.get_pipe_transport(fd) for fd in (1, 2))

        async def failed_run(failure: ValueError) -> None:
            try:
                raise failure
            finally:
                await drain_launching_output(communication, transport, sys.exception())

        try:
            await asyncio.wait_for(exited.wait(), 5)
            assert process.returncode == 0
            assert not communication.done()

            if ending == "cancelled_during_drain":
                draining = asyncio.create_task(
                    drain_launching_output(communication, transport, None)
                )
                await asyncio.wait((draining,), timeout=0)
                assert not draining.done()
                draining.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await draining
            elif ending == "timeout":
                with pytest.raises(AssertionError, match="pipes remained open 10 s"):
                    await drain_launching_output(communication, transport, None)
            else:
                with pytest.raises(ValueError, match="original failure") as failure:
                    await failed_run(original_failure)
                assert failure.value is original_failure
                assert "pipes remained open 10 s" in original_failure.__notes__[0]

            assert communication.cancelled()
            assert transport.is_closing()
            assert all(reader is not None and reader.is_closing() for reader in readers)
        finally:
            transport.close()
            communication.cancel()
            await asyncio.gather(communication, return_exceptions=True)


def observed_pid(pid: int | None) -> str:
    if pid is None or pid <= 0:
        return "unavailable"
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "absent"
    except OSError:
        return "unavailable"
    return "pid_present"


def observed_directory(path: Path) -> str:
    try:
        directory = DirectoryAnchor.open_path(path)
        directory.close()
    except FileNotFoundError:
        return "absent"
    except (OSError, FilesystemError):
        return "unavailable"
    return "present"


def observed_socket_directory(path: Path) -> str:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with os.scandir(descriptor) as entries:
                return "empty" if next(entries, None) is None else "not_empty"
        finally:
            os.close(descriptor)
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "unavailable"


def fail_installed_fixture_exit_cleanup(
    report: CommandResult,
    closure: ClosureReport,
    exit_code: int,
    state_root: Path,
    original_state_root: DirectoryIdentity | None,
    runtime_root: Path,
    sockets: Path,
    supervisor_pid: int,
    command_pid: int | None,
    stderr: bytes,
) -> Never:
    journal = observe_installed_journal(
        state_root, original_state_root, runtime_root, report
    )
    runtime_directory = (
        observed_directory(runtime_root)
        if runtime_root.parent == state_root / closure.invocation_id
        else "unavailable"
    )
    pytest.fail(
        f"Expected CLOSED after fixture exit, got {closure.state.value}. "
        f"Original outcome={closure.original_outcome.value}, "
        f"nonzero exit={exit_code != 0}, revision={closure.revision}, "
        f"unresolved records={closure.unresolved_count}. "
        f"After CLI exit, command PID={observed_pid(command_pid)}, "
        f"socket directory={observed_socket_directory(sockets)}, "
        f"supervisor PID={observed_pid(supervisor_pid)}, "
        f"Runtime directory={runtime_directory}, "
        f"invocation journal={journal.state}, visible revision={journal.revision}, "
        f"terminal inventory visible={journal.terminal_inventory}. "
        f"Parent final removal={observe_final_removal(stderr, report)}.",
        pytrace=False,
    )


@pytest.mark.parametrize(
    ("changing", "expected"),
    [
        (
            "valid",
            "requested=True, reply=before_cutoff, "
            "reap=unconfirmed, release=unconfirmed",
        ),
        (
            "legacy_nonzero",
            "requested=True, reply=before_cutoff, reap=nonzero_before_cutoff, "
            "release=unconfirmed",
        ),
        (
            "extended_late_signal",
            "requested=True, reply=before_cutoff, reap=nonzero_at_or_after_cutoff, "
            "release=unconfirmed, helper_exit=other_signal, owner_signal_sent=False",
        ),
        ("extended_missing_exit", "unavailable"),
        ("extended_missing_send", "unavailable"),
        ("extended_null_exit", "unavailable"),
        ("extended_null_send", "unavailable"),
        ("extended_raw_status", "unavailable"),
        ("extended_numeric_send", "unavailable"),
        ("extended_zero_reap", "ambiguous"),
        ("extended_no_reap", "ambiguous"),
        ("extended_unrequested_exit", "ambiguous"),
        ("wrong_revision", "ambiguous"),
        ("wrong_id", "ambiguous"),
        ("unrequested_reply", "ambiguous"),
        ("release_without_reap", "ambiguous"),
        ("reap_before_reply", "ambiguous"),
        (
            "early_boundary",
            "requested=False, reply=unconfirmed, reap=unconfirmed, release=unconfirmed",
        ),
        ("duplicate", "ambiguous"),
        ("duplicate_key", "unavailable"),
        ("unknown_field", "unavailable"),
        ("truncated", "unavailable"),
        ("as_raw_text", "unavailable"),
        ("overlong_line", "unavailable"),
        ("overflow", "unavailable"),
        ("too_many_lines", "unavailable"),
    ],
)
def test_installed_final_removal_projects_only_exact_parent_event(
    changing: str, expected: str
) -> None:
    invocation_id = "a" * 32
    report = CommandResult(
        outcome=OriginalOutcome.FAILED,
        reason="cleanup_unknown",
        invocation_id=invocation_id,
        cleanup=ClosureReport(
            invocation_id=invocation_id,
            resource_id=None,
            revision=21,
            state=CleanupOutcome.UNKNOWN,
            original_outcome=OriginalOutcome.FAILED,
            cleanup_outcome=CleanupOutcome.UNKNOWN,
            unresolved_count=0,
            samples=(),
            cleanup_reference=CleanupReference(invocation_id=invocation_id),
        ),
    )
    record: JsonObject = {
        "schema_version": 1,
        "timestamp": "private-not-projected",
        "level": "DEBUG",
        "component": "conformance.lifetime",
        "event": "conformance.lifetime.final_removal_unknown",
        "message": "private-not-projected",
        "logger": "kora",
        "instance_id": "parent",
        "invocation_id": invocation_id,
        "revision": 21,
        "requested": True,
        "reply": "before_cutoff",
        "reap": "unconfirmed",
        "release": "unconfirmed",
    }
    if changing == "legacy_nonzero":
        record["reap"] = "nonzero_before_cutoff"
    if changing.startswith("extended_"):
        record["reap"] = "nonzero_at_or_after_cutoff"
        record["helper_exit"] = "other_signal"
        record["owner_signal_sent"] = False
    if changing == "extended_missing_exit":
        del record["helper_exit"]
    if changing == "extended_missing_send":
        del record["owner_signal_sent"]
    if changing == "extended_null_exit":
        record["helper_exit"] = None
    if changing == "extended_null_send":
        record["owner_signal_sent"] = None
    if changing == "extended_raw_status":
        record["helper_exit"] = "private-not-projected"
    if changing == "extended_numeric_send":
        record["owner_signal_sent"] = 1
    if changing == "extended_zero_reap":
        record["reap"] = "before_cutoff"
    if changing == "extended_no_reap":
        record["reap"] = "unconfirmed"
    if changing == "extended_unrequested_exit":
        record["requested"] = False
        record["reply"] = "unconfirmed"
    if changing == "wrong_revision":
        record["revision"] = 20
    if changing == "wrong_id":
        record["invocation_id"] = "b" * 32
    if changing in {"unrequested_reply", "early_boundary"}:
        record["requested"] = False
    if changing == "early_boundary":
        record["reply"] = "unconfirmed"
    if changing == "release_without_reap":
        record["release"] = "before_cutoff"
    if changing == "reap_before_reply":
        record["reply"] = "at_or_after_cutoff"
        record["reap"] = "before_cutoff"
    if changing == "unknown_field":
        record["data"] = "private-not-projected"
    stderr = json.dumps(record).encode() + b"\n"
    if changing == "duplicate":
        stderr *= 2
    if changing == "duplicate_key":
        stderr = stderr.replace(b'"reply":', b'"reply":"unconfirmed","reply":')
    if changing == "truncated":
        stderr = stderr[:-2]
    if changing == "as_raw_text":
        stderr = b"private-not-projected\n"
    if changing == "overlong_line":
        stderr = b" " * 4097 + stderr
    if changing == "overflow":
        stderr = b" " * 65536 + stderr
    if changing == "too_many_lines":
        stderr = b"{}\n" * 256 + stderr
    assert observe_final_removal(stderr, report) == expected


@pytest.mark.parametrize(
    ("mode", "projection"),
    [
        (
            "early",
            "requested=False, reply=unconfirmed, reap=unconfirmed, release=unconfirmed",
        ),
        (
            "held",
            "requested=True, reply=before_cutoff, reap=unconfirmed, "
            "release=unconfirmed",
        ),
        (
            "fallback",
            "requested=True, reply=unconfirmed, reap=nonzero_before_cutoff, "
            "release=unconfirmed, helper_exit=nonzero_exit, owner_signal_sent=False",
        ),
        (
            "nonzero_exit",
            "requested=True, reply=before_cutoff, reap=nonzero_before_cutoff, "
            "release=unconfirmed, helper_exit=nonzero_exit, owner_signal_sent=False",
        ),
        (
            "term",
            "requested=True, reply=before_cutoff, reap=nonzero_before_cutoff, "
            "release=unconfirmed, helper_exit=term, owner_signal_sent=True",
        ),
        (
            "nonzero_after_term",
            "requested=True, reply=before_cutoff, reap=nonzero_before_cutoff, "
            "release=unconfirmed, helper_exit=nonzero_exit, owner_signal_sent=True",
        ),
        (
            "kill",
            "requested=True, reply=before_cutoff, reap=nonzero_before_cutoff, "
            "release=unconfirmed, helper_exit=kill, owner_signal_sent=True",
        ),
        ("disabled", "unavailable"),
        ("positive", "unavailable"),
    ],
)
def test_installed_final_removal_uses_original_parent_observations(
    installed_conformance: InstalledTooling, tmp_path: Path, mode: str, projection: str
) -> None:
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    process = subprocess.run(
        [
            str(installed_conformance.python),
            "-I",
            str(Path(__file__).with_name("final_removal_observation_probe.py")),
            str(home),
            mode,
        ],
        env=installed_conformance.environment({"HOME": str(home)}),
        cwd=installed_conformance.outside,
        capture_output=True,
        check=False,
        timeout=15,
    )
    assert process.returncode == 0
    report = CommandResult.model_validate_json(process.stdout)
    assert report.cleanup is not None
    assert report.cleanup.original_outcome is OriginalOutcome.FAILED
    assert report.cleanup.state is (
        CleanupOutcome.CLOSED if mode == "positive" else CleanupOutcome.UNKNOWN
    )
    assert observe_final_removal(process.stderr, report) == projection
    assert process.stderr.count(
        b'"event":"conformance.lifetime.final_removal_unknown"'
    ) == (0 if mode in {"disabled", "positive"} else 1)


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("current", JournalObservation("visible", 21, True)),
        ("previous", JournalObservation("visible", 20)),
        ("wrong_directory", JournalObservation("mismatch")),
        ("wrong_report", JournalObservation("mismatch")),
        ("wrong_feedback", JournalObservation("mismatch")),
        ("linked_invocation", JournalObservation("unavailable")),
        ("missing_root", JournalObservation("unavailable")),
        ("missing_invocation", JournalObservation("invocation_absent")),
        ("missing_journal", JournalObservation("journal_absent")),
        ("oversized_journal", JournalObservation("unavailable")),
        ("replaced_root", JournalObservation("mismatch")),
    ],
)
def test_installed_fixture_exit_observes_exact_journal(
    tmp_path: Path, case: str, expected: JournalObservation
) -> None:
    state_root = installed_conformance_state(tmp_path)
    invocation_id = new_operation_id()
    invocation_path = state_root / invocation_id
    runtime_root = invocation_path / new_operation_id()
    closure = ClosureReport(
        invocation_id=invocation_id,
        resource_id=None,
        revision=21,
        original_outcome=OriginalOutcome.FAILED,
        state=CleanupOutcome.UNKNOWN,
        cleanup_outcome=CleanupOutcome.UNKNOWN,
        unresolved_count=0,
        samples=(),
        cleanup_reference=CleanupReference(invocation_id=invocation_id),
    )
    report = CommandResult(
        outcome=OriginalOutcome.FAILED,
        reason="cleanup_unknown",
        invocation_id=new_operation_id() if case == "wrong_report" else invocation_id,
        cleanup=closure,
    )
    if case != "missing_root":
        state_root.mkdir(mode=0o700, parents=True)
    original_state_root = installed_state_root_identity(state_root)
    if case == "replaced_root":
        state_root.rename(state_root.with_name("previous-state-root"))
        state_root.mkdir(mode=0o700)
    if case == "linked_invocation":
        invocation_path.symlink_to(tmp_path, target_is_directory=True)
    if case in {
        "current",
        "previous",
        "wrong_directory",
        "missing_journal",
        "oversized_journal",
    }:
        invocation_path.mkdir(mode=0o700)
    if case == "oversized_journal":
        oversized = invocation_path / "journal"
        oversized.touch(mode=0o600, exist_ok=False)
        with oversized.open("r+b") as journal_file:
            journal_file.truncate(1_048_577)
    if case in {"current", "previous", "wrong_directory"}:
        owner = NativeIdentityReader().read(os.getpid()).process
        assert owner is not None
        revision = 20 if case == "previous" else 21
        with ExitStack() as resources:
            root = DirectoryAnchor.open_path(state_root)
            resources.callback(root.close)
            directory = DirectoryAnchor.open_path(invocation_path)
            resources.callback(directory.close)
            snapshot = JournalSnapshot(
                invocation_id=invocation_id,
                owner=owner.identity,
                generation=1,
                revision=revision,
                admission_open=False,
                original_outcome=OriginalOutcome.FAILED,
                root=root.identity,
                directory=root.identity
                if case == "wrong_directory"
                else directory.identity,
                ancestors=root.ancestors,
                entries=(
                    JournalEntry(
                        resource_id=runtime_root.name,
                        parent_resource_id=None,
                        kind=ResourceKind.TEMPORARY_TREE,
                        state=ResourceState.CLOSED,
                        revision=revision,
                        tree_name=runtime_root.name,
                    ),
                ),
            )
            descriptor = os.open(
                "journal",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory.descriptor,
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as journal_file:
                journal_file.write(snapshot.model_dump_json())
    if case == "wrong_feedback":
        runtime_root = state_root / new_operation_id() / runtime_root.name

    assert (
        observe_installed_journal(state_root, original_state_root, runtime_root, report)
        == expected
    )


def assert_ordinary_session(root: Path, state_root: Path, mode: str) -> None:
    assert root.parent.parent.parent == state_root
    assert root.name == ("case-2" if mode == "second_pytest_exit" else "case-1")
    with closing(DirectoryAnchor.open_path(root.parent.parent)) as invocation:
        journal = read_journal(invocation)
        trees = [
            entry
            for entry in journal.entries
            if entry.kind is ResourceKind.TEMPORARY_TREE
        ]
        assert len(trees) == 2
        startup, ordinary = trees
        assert any(
            entry.kind is ResourceKind.PROCESS_DOMAIN
            and entry.parent_resource_id == startup.resource_id
            for entry in journal.entries
        )
        assert ordinary.state is ResourceState.ACTIVE
        registration = ordinary.registration
        assert isinstance(registration, TemporaryTreeRegistration)
        assert registration.name == root.parent.name
        identity = DirectoryIdentity(
            name=registration.name,
            device=registration.device,
            inode=registration.inode,
            owner_uid=registration.owner_uid,
        )
        with closing(invocation.open_child(identity)) as tree:
            assert os.listdir(tree.descriptor) == [root.name]
    if mode == "partial_pytest_exit":
        assert not list(root.iterdir())
    else:
        assert (root / "workspace").is_dir()
        assert len(list(root.iterdir())) == 5


async def installed_launching_run(
    installed: InstalledTooling, tmp_path: Path, mode: str
) -> tuple[CommandResult, int, Path, int, bytes]:
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    config = tmp_path / "launching.json"
    config.write_text('{"prefix":"installed-"}')
    data = tmp_path / "exercise.json"
    with TemporaryDirectory(prefix="kora-launch-", dir="/tmp") as temporary:
        endpoint_path = Path(temporary) / "feedback"
        data.write_text(json.dumps({"mode": mode, "feedback": str(endpoint_path)}))
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(endpoint_path))
            listener.listen(1)
            listener.setblocking(False)
            loop = asyncio.get_running_loop()
            arguments = installed.command(
                "conformance",
                "harness",
                "launching",
                "--config",
                str(config),
                "--fixtures",
                "kora_tooling_fixture.fixtures_launching",
                "--fixture-data",
                str(data),
            )
            environment = {"HOME": str(home)}
            if mode == "runtime_fixture_exit":
                environment["KORA_LOG_FORMAT"] = "json"
                environment["KORA_LOG_COMPONENT_LEVELS"] = "conformance.lifetime=DEBUG"
            if mode.startswith("runtime_") and service_cgroup(sys.platform) is not None:
                arguments = [
                    "/bin/bash",
                    str(REPOSITORY / "scripts/ci/run-local-runtime-tests.sh"),
                    "/usr/bin/env",
                    *(f"{name}={value}" for name, value in environment.items()),
                    *arguments,
                ]
            transport, protocol = await loop.subprocess_exec(
                lambda: asyncio.subprocess.SubprocessStreamProtocol(
                    limit=65536, loop=loop
                ),
                *arguments,
                cwd=installed.outside,
                env=installed.environment(environment),
                stdin=None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            process = asyncio.subprocess.Process(transport, protocol, loop)
            communication = asyncio.create_task(process.communicate())
            feedback = asyncio.create_task(loop.sock_accept(listener))
            state_root = installed_conformance_state(home)
            original_state_root: DirectoryIdentity | None = None
            try:
                async with asyncio.timeout(40):
                    await asyncio.wait(
                        (feedback, communication), return_when=asyncio.FIRST_COMPLETED
                    )
                    if not feedback.done():
                        assert communication.done()
                        result = CommandResult.model_validate_json(
                            communication.result()[0]
                        )
                        pytest.fail(
                            f"conformance exited before its fixture reported: {result}"
                        )
                    connection, _ = feedback.result()
                    with connection:
                        connection.setblocking(False)
                        payload = bytearray()
                        while not payload.endswith(b"\n"):
                            chunk = await loop.sock_recv(connection, 4096)
                            assert chunk
                            payload.extend(chunk)
                            assert len(payload) <= 8192
                        evidence = json.loads(payload)
                        pid = evidence["pid"]
                        command_pid = evidence.get("command_pid")
                        root = Path(evidence["root"])
                        assert isinstance(pid, int)
                        assert root.is_dir()
                        os.kill(pid, 0)
                        if command_pid is not None:
                            assert isinstance(command_pid, int)
                            os.kill(command_pid, 0)
                        if not mode.startswith("runtime_"):
                            assert_ordinary_session(root, state_root, mode)
                        await loop.sock_sendall(connection, b"a")
                        if (
                            mode == "runtime_fixture_exit"
                            and root.parent.parent == state_root
                        ):
                            original_state_root = installed_state_root_identity(
                                state_root
                            )
                    if mode == "installed_cancel":
                        process.send_signal(signal.SIGINT)
                    stdout, stderr = await asyncio.shield(communication)
                    assert process.returncode is not None
                    report = CommandResult.model_validate_json(stdout)
                    sockets = Path(temporary) / "sockets"
                    if (
                        mode == "runtime_fixture_exit"
                        and report.cleanup is not None
                        and report.cleanup.state is CleanupOutcome.UNKNOWN
                    ):
                        fail_installed_fixture_exit_cleanup(
                            report,
                            report.cleanup,
                            process.returncode,
                            state_root,
                            original_state_root,
                            root,
                            sockets,
                            pid,
                            command_pid,
                            stderr,
                        )
                    if command_pid is not None:
                        with pytest.raises(ProcessLookupError):
                            os.kill(command_pid, 0)
                        assert not tuple(sockets.iterdir()), report
                    if not mode.startswith("runtime_"):
                        assert not root.parent.exists()
                        assert not root.parent.parent.exists()
                    return report, pid, root, process.returncode, stdout + stderr
            finally:
                await cancel_task(feedback)
                try:
                    if process.returncode is None:
                        process.send_signal(signal.SIGTERM)
                        try:
                            await asyncio.wait_for(process.wait(), 10)
                        except TimeoutError:
                            process.kill()
                            await asyncio.wait_for(process.wait(), 10)
                finally:
                    await drain_launching_output(
                        communication, transport, sys.exception()
                    )


@pytest.mark.asyncio
async def test_installed_harness_uses_case_context(
    installed_conformance: InstalledTooling, tmp_path: Path
) -> None:
    mode = "success"

    report, pid, root, code, output = await installed_launching_run(
        installed_conformance, tmp_path, mode
    )

    assert code == 0
    assert report.completed == report.expected == 10
    assert report.cleanup is not None
    assert report.cleanup.state is CleanupOutcome.CLOSED
    assert not root.exists()
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert str(root).encode() not in output


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["complete", "fixture_exit"])
async def test_installed_local_runtime_parent_confirms_closure(
    installed_conformance: InstalledTooling, tmp_path: Path, ending: str
) -> None:
    report, pid, root, code, output = await installed_launching_run(
        installed_conformance, tmp_path, f"runtime_{ending}"
    )

    expected = (
        OriginalOutcome.COMPLETE if ending == "complete" else OriginalOutcome.FAILED
    )
    assert (code == 0) is (ending == "complete"), report.model_dump_json()
    assert report.cleanup is not None
    assert report.cleanup.original_outcome is expected
    assert report.cleanup.state is CleanupOutcome.CLOSED
    assert not root.exists()
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    if str(root).encode() in output:
        pytest.fail(
            "Installed conformance disclosed the Runtime directory", pytrace=False
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "failure",
        "installed_cancel",
        "pytest_exit",
        "partial_pytest_exit",
        "second_pytest_exit",
    ],
)
async def test_installed_harness_releases_every_ending(
    installed_conformance: InstalledTooling, tmp_path: Path, mode: str
) -> None:
    expected = (
        OriginalOutcome.CANCELLED
        if mode == "installed_cancel"
        else OriginalOutcome.FAILED
    )

    report, pid, root, code, output = await installed_launching_run(
        installed_conformance, tmp_path, mode
    )

    assert code != 0
    assert report.outcome is expected
    assert report.cleanup is not None
    assert report.cleanup.state is CleanupOutcome.CLOSED
    assert not root.exists()
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert str(root).encode() not in output
