import asyncio
import json
import os
import signal
import socket
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

import pytest

from kora.cli.conformance import CommandResult
from kora.conformance.journal import JournalSnapshot
from kora.ir.vcs_ref_json import decode_strict_json
from kora.plugins.runtime.local.pi_read_stage import (
    PI_READ_FILE,
    PI_READ_FIXTURES,
    PI_READ_KEY,
    PI_READ_TEXT,
    PiReadInputs,
    PiReadObserved,
)
from kora.protocols.lifetime import (
    CleanupOutcome,
    CleanupReference,
    ClosureReport,
    InvocationId,
    LocalRuntimeRegistration,
    OriginalOutcome,
    ResourceState,
)
from kora.protocols.time import SystemClock
from kora.runner.channels import (
    BoundedChannel,
)
from kora.runner.filesystem import DirectoryAnchor, FileIdentity
from kora.runner.identity import IdentityState, NativeIdentityReader
from tests.plugins.harness.claude.scripted_model import end_stream, tool_stream
from tests.plugins.runtime.local.pi_native_support import (
    MODEL,
    SECOND,
    ModelPeer,
    receive_staged_pi_report,
    tool_result,
)
from tests.plugins.runtime.local.pi_native_support import (
    stage_path as stage_path,
)
from tests.plugins.runtime.local.test_scoped_shell import (
    assert_gone,
)
from tests.support.configured_conformance import (
    installed_conformance as installed_conformance,
)
from tests.support.provider_tooling import InstalledTooling


def verify_pi_read_started(
    observed: PiReadObserved, runner: int, started: NativeIdentityReader
) -> None:
    assert observed.sdk.process.pid != observed.read.process.pid
    for registration in (observed.sdk, observed.read):
        child = started.read(registration.process.pid).process
        assert child is not None
        assert not child.dead
        assert child.identity == registration.process
        assert child.parent_pid == runner
        assert child.process_group_id == registration.process_group_id
        assert child.session_id == registration.session_id
        assert child.process_group_id == child.session_id == child.identity.pid


async def installed_pi_read(
    installed: InstalledTooling, stage: Path, witness: Path, mode: str
) -> None:
    home = witness / "home"
    home.mkdir(mode=0o700)
    config = witness / "config.json"
    config.write_text('{"prefix":"installed-"}')
    feedback = witness / "feedback"
    data = witness / "data.json"
    data.write_text(json.dumps({"feedback": str(feedback)}))
    scan = DirectoryAnchor.open_path(stage)
    try:
        identity = scan.identity
    finally:
        scan.close()
    manifest = (stage.parent / "ordinary-manifest.sha256").read_text().strip()
    model_ready = asyncio.Event()
    peer = ModelPeer(
        response_gate=model_ready,
        responses=(
            tool_stream(MODEL, "read", {"path": PI_READ_FILE}),
            end_stream(MODEL, 1),
        ),
        key=PI_READ_KEY,
    )
    loop = asyncio.get_running_loop()
    reader = NativeIdentityReader()
    with (
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener,
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as reports,
    ):
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.setblocking(False)
        _, port = cast(tuple[str, int], listener.getsockname())
        server = await asyncio.start_server(
            peer.accept, sock=listener.dup(), limit=16384
        )
        reports.bind(str(feedback))
        reports.listen()
        reports.setblocking(False)
        outside = reader.read(os.getpid()).process
        assert outside is not None
        socket_stat = feedback.lstat()
        metadata = os.fstat(listener.fileno())
        inputs = PiReadInputs(
            installation=str(stage),
            identity=identity,
            manifest="0" * 64 if mode == "substituted" else manifest,
            port=port,
            feedback=str(feedback),
            feedback_identity=FileIdentity(
                name=feedback.name,
                device=socket_stat.st_dev,
                inode=socket_stat.st_ino,
                owner_uid=socket_stat.st_uid,
            ),
            feedback_owner=outside.identity,
        )
        environment = installed.environment({"HOME": str(home)})
        reading, writing = os.pipe()
        try:
            if mode == "ordinary":
                environment["KORA_CONFORMANCE_PI_READ_FD"] = str(reading)
                argv = installed.command(
                    "conformance",
                    "harness",
                    "launching",
                    "--config",
                    str(config),
                    "--fixtures",
                    PI_READ_FIXTURES,
                    "--fixture-data",
                    str(data),
                )
                inherited = (reading,)
            else:
                receipt = json.dumps(
                    {
                        "inputs": inputs.model_dump(mode="json"),
                        "listener": [metadata.st_dev, metadata.st_ino, metadata.st_uid],
                        "descriptor": listener.fileno(),
                    }
                )
                launcher = {
                    "before_checkpoint": (
                        "-c",
                        "from kora_tooling_fixture.pi_lifetime_recovery_parent import "
                        "main, BeforeSettlementCommand\n"
                        "raise SystemExit(main(BeforeSettlementCommand))",
                    ),
                    "late_unknown": (
                        "-c",
                        "from kora_tooling_fixture.pi_lifetime_parent import "
                        "main, RetainedSettlementCommand\n"
                        "raise SystemExit(main(RetainedSettlementCommand))",
                    ),
                    "recovery": (
                        "-m",
                        "kora_tooling_fixture.pi_lifetime_recovery_parent",
                    ),
                }.get(mode, ("-m", "kora_tooling_fixture.pi_lifetime_parent"))
                argv = [
                    str(installed.python),
                    "-I",
                    *launcher,
                    receipt,
                    str(config),
                    str(data),
                ]
                inherited = (listener.fileno(),)
            async with server:
                process = await asyncio.create_subprocess_exec(
                    *argv,
                    cwd=installed.outside,
                    env=environment,
                    pass_fds=inherited,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                finished = asyncio.create_task(process.communicate())
                timeout = asyncio.timeout(45)
                complete_remaining_ms: int | None = None
                ack_remaining_ms: int | None = None
                try:
                    async with timeout:
                        deadline = timeout.when()
                        assert deadline is not None
                        if mode in ("ordinary", "substituted"):
                            stdout, stderr = await asyncio.shield(finished)
                            report = CommandResult.model_validate_json(stdout)
                            assert report.outcome is OriginalOutcome.FAILED, stderr
                            assert process.returncode == report.exit_code
                            assert peer.connections == 0
                            if mode == "ordinary":
                                assert report.cleanup is not None
                                assert report.cleanup.state is CleanupOutcome.CLOSED
                                assert b'"reason":"identity_mismatch"' in stderr
                            else:
                                assert report.cleanup is None
                            assert not (witness / "sockets").exists() or not tuple(
                                (witness / "sockets").iterdir()
                            )
                            return
                        fixture, payload = await receive_staged_pi_report(
                            reports, finished
                        )
                        with fixture:
                            report_data = decode_strict_json(payload, 8192, 4)
                            assert isinstance(report_data, dict)
                            pid, runner, root = (
                                report_data["fixture"],
                                report_data["runner"],
                                report_data["root"],
                            )
                            assert isinstance(pid, int)
                            assert isinstance(runner, int)
                            assert isinstance(root, str)
                            model_ready.set()
                            prepared, payload = await receive_staged_pi_report(
                                reports, finished
                            )
                            with prepared:
                                observed = PiReadObserved.model_validate_json(payload)
                                verify_pi_read_started(observed, runner, reader)
                                assert len(peer.requests) == 1
                                if mode == "exit":
                                    await loop.sock_sendall(fixture, b"x")
                                else:
                                    clock = SystemClock()
                                    channel = BoundedChannel(prepared, clock)
                                    operation = observed.read.acquisition_operation_id
                                    await channel.write_frame(
                                        b"commit:" + operation.encode(),
                                        clock.monotonic_ns() + SECOND,
                                    )
                                    complete, payload = await receive_staged_pi_report(
                                        reports, finished
                                    )
                                    with complete:
                                        assert payload == b"complete\n"
                                        complete_remaining_ms = round(
                                            (deadline - loop.time()) * 1000
                                        )
                                    await loop.sock_sendall(fixture, b"a")
                                    ack_remaining_ms = round(
                                        (deadline - loop.time()) * 1000
                                    )
                                stdout, stderr = await asyncio.shield(finished)
                        if mode in ("before_checkpoint", "recovery"):
                            assert process.returncode == -signal.SIGKILL
                            assert not stdout
                            await recover_installed_pi_read(
                                installed,
                                environment,
                                Path(root),
                                observed,
                                durable=mode == "recovery",
                                exercise_replaced_tree=mode == "recovery",
                            )
                            assert len(peer.requests) == 2
                            read = tool_result(peer.requests[-1])
                            assert read["content"] == PI_READ_TEXT
                            assert read["is_error"] is False
                            return
                        report = CommandResult.model_validate_json(stdout)
                        assert report.cleanup is not None, stderr
                        if mode == "late_unknown":
                            assert report.cleanup.state is CleanupOutcome.UNKNOWN
                            assert report.reason == "cleanup_unknown"
                            assert process.returncode == report.exit_code
                            assert report.exit_code != 0
                            await recover_installed_pi_read(
                                installed,
                                environment,
                                Path(root),
                                observed,
                                durable=True,
                            )
                            return
                        assert report.cleanup.state is CleanupOutcome.CLOSED, (
                            report,
                            stderr,
                        )
                        assert not Path(root).exists()
                        assert not tuple((witness / "sockets").iterdir())
                        assert process.returncode == report.exit_code
                        for registration in (observed.sdk, observed.read):
                            assert_gone(registration.process)
                            group = reader.group(registration.process_group_id)
                            assert group.state is IdentityState.PRESENT
                            assert not group.members
                        assert all(request.authorized for request in peer.requests)
                        if mode == "exit":
                            assert report.outcome is OriginalOutcome.FAILED
                            assert len(peer.requests) == 1
                        else:
                            assert report.outcome is OriginalOutcome.COMPLETE
                            assert report.completed == report.expected == 10
                            assert len(peer.requests) == 2
                            result = tool_result(peer.requests[-1])
                            assert result["tool_use_id"] == "toolu_scripted_0"
                            assert result["content"] == PI_READ_TEXT
                            assert result["is_error"] is False
                except TimeoutError as failure:
                    if mode == "success" and timeout.expired():
                        stdout_eof = (
                            None if process.stdout is None else process.stdout.at_eof()
                        )
                        stderr_eof = (
                            None if process.stderr is None else process.stderr.at_eof()
                        )
                        failure.add_note(
                            f"complete_remaining_ms={complete_remaining_ms} "
                            f"ack_remaining_ms={ack_remaining_ms} "
                            f"returncode={process.returncode} "
                            f"communicate_done={finished.done()} "
                            f"communicate_cancelled={finished.cancelled()} "
                            f"stdout_eof={stdout_eof} stderr_eof={stderr_eof}"
                        )
                    raise
                finally:
                    if process.returncode is None:
                        process.send_signal(signal.SIGTERM)
                    await asyncio.wait_for(asyncio.shield(finished), 16)
                    model_ready.set()
                    await asyncio.gather(*peer.tasks)
        finally:
            os.close(reading)
            os.close(writing)


async def recover_installed_pi_read(
    installed: InstalledTooling,
    environment: dict[str, str],
    root: Path,
    observed: PiReadObserved,
    *,
    durable: bool,
    exercise_replaced_tree: bool = False,
) -> None:
    assert root.is_dir()
    journal = JournalSnapshot.model_validate_json(
        (root.parent / "journal").read_bytes()
    )
    (tree,) = [entry for entry in journal.entries if entry.resource_id == root.name]
    assert tree.state is ResourceState.ACTIVE
    (domain,) = [
        entry for entry in journal.entries if entry.parent_resource_id == root.name
    ]
    assert isinstance(domain.registration, LocalRuntimeRegistration)
    expected = ResourceState.CLOSED if durable else ResourceState.ACTIVE
    assert domain.state is expected
    roles = [
        entry
        for entry in journal.entries
        if entry.parent_resource_id == domain.resource_id
    ]
    assert len(roles) == 2
    registrations = [entry.registration for entry in roles]
    assert observed.sdk in registrations
    assert observed.read in registrations
    assert all(entry.state is expected for entry in roles)
    if exercise_replaced_tree:
        retained = root.with_name(root.name + "-retained")
        original = root.stat()
        root.rename(retained)
        root.mkdir(mode=0o700)
        marker = root / "outside-owner"
        marker.write_bytes(b"test-owned substitute")
        try:
            result = await installed_pi_cleanup(
                installed, environment, journal.invocation_id
            )
            assert result.state is CleanupOutcome.UNKNOWN
            assert result.cleanup_reference == CleanupReference(
                invocation_id=journal.invocation_id
            )
            assert marker.read_bytes() == b"test-owned substitute"
            retained_identity = retained.stat()
            assert (retained_identity.st_dev, retained_identity.st_ino) == (
                original.st_dev,
                original.st_ino,
            )
            snapshot = JournalSnapshot.model_validate_json(
                (root.parent / "journal").read_bytes()
            )
            closed = {entry.resource_id: entry for entry in snapshot.entries}
            for process in (domain, *roles):
                assert closed[process.resource_id] == process
            assert closed[tree.resource_id].state is not ResourceState.CLOSED
        finally:
            marker.unlink(missing_ok=True)
            if root.exists():
                root.rmdir()
            if retained.exists():
                retained.rename(root)
    result = await installed_pi_cleanup(installed, environment, journal.invocation_id)
    if durable:
        assert result.state is CleanupOutcome.CLOSED
        assert not root.parent.exists()
    else:
        assert result.state is CleanupOutcome.UNKNOWN
        assert result.cleanup_reference == CleanupReference(
            invocation_id=journal.invocation_id
        )
        assert root.is_dir()
        retained_snapshot = JournalSnapshot.model_validate_json(
            (root.parent / "journal").read_bytes()
        )
        (uncertain,) = [
            entry
            for entry in retained_snapshot.entries
            if entry.resource_id == domain.resource_id
        ]
        assert uncertain.registration == domain.registration
        assert uncertain.state is not ResourceState.CLOSED


async def installed_pi_cleanup(
    installed: InstalledTooling,
    environment: dict[str, str],
    invocation_id: InvocationId,
) -> ClosureReport:
    recovery = await asyncio.create_subprocess_exec(
        *installed.command("conformance", "cleanup", invocation_id),
        cwd=installed.outside,
        env=environment,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await recovery.communicate()
        result = CommandResult.model_validate_json(stdout)
        assert result.invocation_id == invocation_id, stderr
        assert result.cleanup is not None, stderr
        expected = 0 if result.cleanup.state is CleanupOutcome.CLOSED else 1
        assert recovery.returncode == result.exit_code == expected, stderr
        return result.cleanup
    finally:
        if recovery.returncode is None:
            recovery.terminate()
            await asyncio.wait_for(recovery.communicate(), 16)


@pytest.mark.asyncio
async def test_installed_pi_read_closes_the_original_sdk_and_file_helper(
    installed_conformance: InstalledTooling, stage_path: Path
) -> None:
    with TemporaryDirectory(prefix="kora-pi-read-", dir="/tmp") as temporary:
        for mode in (
            "success",
            "exit",
            "ordinary",
            "substituted",
            "recovery",
            "before_checkpoint",
            "late_unknown",
        ):
            witness = Path(temporary).resolve() / mode
            witness.mkdir(mode=0o700)
            await installed_pi_read(installed_conformance, stage_path, witness, mode)
