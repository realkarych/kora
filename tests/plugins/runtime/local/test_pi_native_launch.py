import asyncio
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import zipfile
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from functools import partial
from hashlib import file_digest
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from kora.conformance.capture import Capture
from kora.conformance.common import (
    context_for,
)
from kora.conformance.lifetime import LifetimeError, ParentLifetime
from kora.ir.cost import MAX_TOKEN
from kora.ir.json import JsonObject, JsonObjectField
from kora.ir.vcs_ref_json import canonical_bytes, decode_strict_json
from kora.plugins.harness.pi.bridge_protocol import (
    MAX_FRAME_BYTES,
    MAX_PROMPT_BYTES,
    MAX_USAGE_BYTES,
    BridgeRefused,
)
from kora.plugins.harness.pi.installation import (
    InstallationRefused,
    PiInstallation,
    verify_pi_installation,
)
from kora.plugins.harness.pi.mcp_witness_call import (
    McpWitnessRefused,
)
from kora.plugins.runtime.local.bound_checkout import (
    BoundCheckoutError,
    CheckoutFailure,
)
from kora.plugins.runtime.local.pi_read_session import verify_staged_pi
from kora.plugins.runtime.local.pi_read_stage import (
    PiReadBootstrap,
    PiReadInputs,
    PiReadIntent,
    pi_read_workload,
)
from kora.plugins.runtime.local.reaper import AdoptedReaper
from kora.plugins.runtime.local.runtime import LocalRuntime, LocalRuntimeConfiguration
from kora.protocols.lifetime import (
    CleanupOutcome,
    LifetimeReason,
    LocalRuntimeBinding,
    LocalRuntimeRegistration,
    ProcessDomain,
    ProcessLaunch,
    ProcessRegistration,
    ReservationRequest,
    ResourceId,
    ResourceKind,
    ResourceState,
    TemporaryTreeRegistration,
    TemporaryTreeRequest,
    new_operation_id,
)
from kora.protocols.secret_value import SecretScope, SecretValue
from kora.protocols.time import SystemClock
from kora.runner.channels import (
    BoundedChannel,
    ChannelError,
    ChannelFailure,
    cancel_task,
)
from kora.runner.child_wait import (
    ChildWatch,
    KernelChildWatch,
    Readiness,
    native_direct_child_wait,
)
from kora.runner.filesystem import DirectoryAnchor, FileIdentity
from kora.runner.identity import NativeIdentityReader
from kora.runner.process_stdio import GatedStdio, StdioReader
from kora.runner.processes import start_gated
from scripts.ci.pi_sdk_manifest import write_manifest
from tests.conformance.lifetime_support import (
    ControlledLifetimeClock,
    dispose_test_owner,
    installed_launcher,
    limits,
    retained_journal,
)
from tests.plugins.harness.claude.scripted_model import end_stream
from tests.plugins.harness.codex.selected_gated_stdio import native_environment
from tests.plugins.runtime.local.frames_support import StepClock
from tests.plugins.runtime.local.mcp_witness_peer import (
    RESULT,
)
from tests.plugins.runtime.local.pi_installed_support import (
    doctor,
    installed_session,
    production_refusal,
    retry_closure,
    stop_during_read,
)
from tests.plugins.runtime.local.pi_mcp_witness import (
    parse_mcp_response,
)
from tests.plugins.runtime.local.pi_native_support import (
    AMBIENT,
    FIXTURE_KEY,
    MODEL,
    PROCESS_CLEANUP_NS,
    PROMPT,
    SECOND,
    FixtureFiles,
    PiGate,
    ReceiptWaitClock,
    bash_witness,
    bridge_reply,
    control_challenge,
    leading_block,
    model_peer,
    prepared_channel,
    requested_bash,
    terminal_text_stream,
    usage_stream,
    usage_wire,
    witness,
)
from tests.plugins.runtime.local.pi_native_support import (
    installation as installation,
)
from tests.plugins.runtime.local.pi_native_support import (
    kora_capture as kora_capture,
)
from tests.plugins.runtime.local.pi_native_support import (
    mcp_witness_installation as mcp_witness_installation,
)
from tests.plugins.runtime.local.pi_native_support import (
    stage_path as stage_path,
)
from tests.plugins.runtime.local.test_scoped_file import (
    ReceiptReaper,
)
from tests.support.local_peers import until


@pytest.fixture
def copied_stage(stage_path: Path, tmp_path: Path) -> Generator[Path]:
    with TemporaryDirectory(dir=tmp_path.resolve()) as directory:
        yield shutil.copytree(stage_path, Path(directory) / "stage")


@pytest.fixture(scope="module")
def materialized_stage(stage_path: Path) -> Generator[PiInstallation]:
    manifest_digest = (
        (stage_path.parent / "ordinary-manifest.sha256").read_text().strip()
    )
    platform = "linux-x64" if sys.platform == "linux" else "darwin-arm64"
    with TemporaryDirectory(prefix="pi-transfer-", dir="/tmp") as directory:
        parent = Path(directory).resolve()
        archive = parent / "ordinary.zip"
        with zipfile.ZipFile(
            archive, "x", compression=zipfile.ZIP_STORED, allowZip64=False
        ) as package:
            for path in sorted(stage_path.rglob("*")):
                package.write(path, path.relative_to(stage_path).as_posix())
        with archive.open("rb") as stream:
            archive_digest = file_digest(stream, "sha256").hexdigest()
        candidate = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "scripts.release.materialize_pi_installation",
                "--archive",
                str(archive),
                "--platform",
                platform,
                "--archive-sha256",
                archive_digest,
                "--manifest-sha256",
                manifest_digest,
                "--destination-parent",
                str(parent),
            ],
            capture_output=True,
            timeout=60,
            check=False,
        )
        assert candidate.returncode == 0, candidate.stderr
        output = Path(os.fsdecode(candidate.stdout.removesuffix(b"\n")))
        assert output.parent == parent
        assert output.stat().st_ino != stage_path.stat().st_ino
        clock = SystemClock()
        yield verify_pi_installation(
            output,
            clock.monotonic_ns() + 15 * SECOND,
            clock,
            expected_digest=manifest_digest,
            stable_placement=True,
        )


@pytest.mark.asyncio
async def test_pi_sdk_uses_closed_session_and_reaps(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    await assert_closed_pi_session(installation, tmp_path, kora_capture)


@pytest.mark.asyncio
async def test_pi_sdk_uses_closed_session_and_reaps_after_materialization(
    materialized_stage: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    await assert_closed_pi_session(materialized_stage, tmp_path, kora_capture)


@pytest.mark.asyncio
async def test_staged_pi_refuses_unsupported_installation_placement(
    tmp_path: Path,
) -> None:
    parent = tmp_path.resolve() / "unsupported"
    parent.mkdir(mode=0o700)
    root = parent / "stage"
    installed = root / "installed"
    bridge = installed / "bridge"
    dist = bridge / "dist"
    for directory in (root, installed, bridge, dist):
        directory.mkdir(mode=0o700)
    node = installed / "node"
    for path in (node, dist / "bridge.js", dist / "standard_entry.js"):
        path.write_bytes(b"fixture data")
        path.chmod(0o600)
    node.chmod(0o700)
    digest = write_manifest(root)
    (root / "manifest.json").chmod(0o600)
    anchor = DirectoryAnchor.open_path(root)
    try:
        identity = anchor.identity
    finally:
        anchor.close()
    owner = NativeIdentityReader().read(os.getpid()).process
    assert owner is not None
    unused_feedback = node.stat()
    clock = SystemClock()
    cutoff = clock.monotonic_ns() + 15 * SECOND
    stage = PiReadBootstrap(
        inputs=PiReadInputs(
            installation=str(root),
            identity=identity,
            manifest=digest,
            port=1,
            feedback=node.name,
            feedback_identity=FileIdentity(
                name=node.name,
                device=unused_feedback.st_dev,
                inode=unused_feedback.st_ino,
                owner_uid=unused_feedback.st_uid,
            ),
            feedback_owner=owner.identity,
        ),
        binding=LocalRuntimeBinding(
            execution_domain_id="fixture",
            state_root_resource_id=new_operation_id(),
            attempt_id="fixture",
            launch_nonce=new_operation_id(),
            request_digest=f"sha256:{digest}",
        ),
        invocation=new_operation_id(),
        cutoff_ns=cutoff,
    )
    selected = await verify_staged_pi(stage, clock)
    parent.chmod(0o770)
    verify_pi_installation(root, cutoff, clock, expected_digest=digest)
    with pytest.raises(InstallationRefused, match="pi_installation_refused"):
        await verify_staged_pi(stage, clock)
    with pytest.raises(InstallationRefused, match="pi_installation_refused"):
        selected.recheck(cutoff, clock)


async def assert_closed_pi_session(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    reaper = ReceiptReaper()
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, capture=kora_capture, reaper=reaper) as gate,
    ):
        original_entries = frozenset(tmp_path.rglob("*"))
        await gate.start(peer.origin)
        registration = gate.owner.registration
        assert registration is not None
        assert peer.requests == []
        with pytest.raises(BridgeRefused) as used:
            await gate.start(peer.origin)
        assert used.value.code == "protocol"
        await gate.assert_grant_reuse_refused(peer.origin)
        assert gate.owner.registration is registration
        assert kora_capture.scope.registered_count() == 0
        await gate.key(kora_capture)
        assert peer.requests == []

        def unexpected_resolution() -> SecretValue:
            raise AssertionError("a consumed credential phase cannot resolve a key")

        with pytest.raises(BridgeRefused) as replayed:
            await gate.credential(unexpected_resolution)
        assert replayed.value.code == "protocol"
        reader = NativeIdentityReader(clock=gate.clock)
        arguments = reader.arguments(gate.pid)
        environment = native_environment(gate.pid) if sys.platform == "linux" else None
        transport = gate.streams[1].transport
        assert isinstance(transport, asyncio.Transport)

        async with asyncio.TaskGroup() as tasks:
            transport.pause_reading()
            try:
                pending = tasks.create_task(gate.prompt(PROMPT))
                await gate.wait_for_terminal_exit()
            finally:
                transport.resume_reading()
        assert pending.result() == "done"
        assert gate.owner.registration is registration
        assert gate.owner.returncode is None
        assert reaper.receipts == []
        assert not gate.closed
        result = await gate.release(natural=True)

        assert result == 0
        assert reaper.receipts == [registration.process.pid]
        gate.assert_reaped()
        assert len(peer.requests) == 1
        (request,) = peer.requests
        assert request.line == "POST /v1/messages?beta=true HTTP/1.1"
        assert request.authorized
        assert request.document["model"] == MODEL
        assert request.document["stream"] is True
        assert request.document.get("tools", []) == []
        assert request.document["messages"] == [
            {"role": "user", "content": [{"type": "text", "text": PROMPT}]}
        ]
        assert "<addendum>" not in model_system_text(request.document)
        assert AMBIENT not in repr(request.document)
        assert FIXTURE_KEY not in repr(request.document)
        assert FIXTURE_KEY not in repr(gate.recipe)
        diagnostics = kora_capture.finish()
        assert [
            record["outcome"]
            for record in diagnostics
            if record.get("event") == "runtime.local.pi_session"
        ] == ["activated", "released"]
        assert all(
            sensitive not in repr(diagnostics)
            for sensitive in (FIXTURE_KEY, PROMPT, str(gate.checkout.path), AMBIENT)
        )
        assert arguments == tuple(os.fsencode(value) for value in gate.recipe.argv)
        if sys.platform == "linux":
            assert environment == frozenset(
                os.fsencode(f"{item.name}={item.value}")
                for item in gate.recipe.environment
            ).union({b""})
        assert frozenset(tmp_path.rglob("*")) == original_entries
        assert all(
            FIXTURE_KEY.encode() not in file.read_bytes()
            for file in tmp_path.rglob("*")
            if file.is_file()
        )


@pytest.mark.asyncio
async def test_pi_sdk_refuses_foreign_credential_scope(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    foreign_scope = SecretScope(kora_capture.diagnostics)
    try:
        async with (
            model_peer() as peer,
            witness(installation, tmp_path, capture=kora_capture) as gate,
        ):
            await gate.start(peer.origin)
            with pytest.raises(BridgeRefused) as foreign:
                await gate.credential(
                    lambda: foreign_scope.admit("different-pi-fixture-scope")
                )
            assert foreign.value.code == "protocol"
            assert gate.stopped
            await until(lambda: gate.closed)
            gate.assert_reaped()
            assert kora_capture.scope.registered_count() == 0
            assert peer.requests == []
    finally:
        foreign_scope.release()


@pytest.mark.asyncio
async def test_pi_sdk_refuses_replaced_role_before_launch(
    installation: PiInstallation, tmp_path: Path
) -> None:
    async with model_peer() as peer, witness(installation, tmp_path) as gate:
        role = tmp_path / "role"
        displaced = tmp_path / "displaced-role"
        role.rename(displaced)
        role.mkdir(mode=0o700)
        try:
            with pytest.raises(BoundCheckoutError) as refused:
                await gate.start(peer.origin)
            assert refused.value.reason is CheckoutFailure.IDENTITY
            with pytest.raises(BridgeRefused):
                _ = gate.owner
            assert await gate.release(natural=False) is None
        finally:
            role.rmdir()
            displaced.rename(role)
        assert gate.closed
        assert peer.connections == 0
        assert peer.requests == []


@pytest.mark.asyncio
async def test_pi_sdk_standard_owner_refuses_verified_witness(
    installation: PiInstallation,
    mcp_witness_installation: PiInstallation,
    tmp_path: Path,
) -> None:
    async with witness(installation, tmp_path) as gate:
        gate.assert_standard_installation_refused(mcp_witness_installation)


@pytest.mark.asyncio
async def test_pi_sdk_refuses_replaced_checkout_before_key(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        original = gate.checkout.path
        original.rename(original.with_name("previous"))
        original.mkdir(mode=0o700)

        with pytest.raises(BoundCheckoutError):
            await gate.key(kora_capture)
        await gate.release(natural=False)

        gate.assert_reaped()
        assert peer.requests == []


@pytest.mark.asyncio
async def test_pi_sdk_cancelled_exchange_settles_original_session(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    async with (
        model_peer(hold=True) as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        registration = gate.owner.registration
        prompt = asyncio.create_task(gate.prompt(PROMPT))
        try:
            async with asyncio.timeout(5):
                await peer.received.wait()
            prompt.cancel()
            with pytest.raises(asyncio.CancelledError):
                await prompt

            assert gate.stopped
            assert gate.owner.registration is registration
            await until(lambda: gate.closed)
            gate.assert_reaped()
            assert len(peer.requests) == 1
        finally:
            if not prompt.done():
                await cancel_task(prompt)


@pytest.mark.asyncio
async def test_pi_sdk_stop_interrupts_blocked_provider_body(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    async with (
        model_peer(hold=True) as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        prompt = asyncio.create_task(gate.prompt(PROMPT))
        async with asyncio.timeout(5):
            await peer.received.wait()

        await gate.release(natural=False)
        with pytest.raises(BridgeRefused):
            await prompt

        gate.assert_reaped()
        assert len(peer.requests) == 1


@pytest.mark.asyncio
async def test_pi_sdk_does_not_forward_redirect(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    async with model_peer() as destination:
        async with (
            model_peer(redirect=destination.origin) as selected,
            witness(installation, tmp_path, capture=kora_capture) as gate,
        ):
            await gate.start(selected.origin)
            await gate.key(kora_capture)

            with pytest.raises(BridgeRefused) as failure:
                await gate.prompt(PROMPT)
            result = await gate.release(natural=True)

            assert failure.value.code == "prompt"
            assert result == 1
            gate.assert_reaped()
            assert len(selected.requests) == 1
            assert destination.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("over_limit", [False, True], ids=["under-limit", "over-limit"])
async def test_pi_sdk_caps_valid_cumulative_provider_body(
    installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    over_limit: bool,
) -> None:
    async with (
        model_peer(padding_records=88 if over_limit else 86) as selected,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(selected.origin)
        await gate.key(kora_capture)

        if over_limit:
            with pytest.raises(BridgeRefused) as failure:
                await gate.prompt(PROMPT)
            assert failure.value.code == "prompt"
        else:
            assert await gate.prompt(PROMPT) == "done"
        result = await gate.release(natural=True)

    assert result == int(over_limit)
    assert len(selected.requests) == 1
    gate.assert_reaped()


@pytest.mark.parametrize("replacement", ["changed", "symlink", "late"])
def test_pi_installation_refuses_changed_entry(
    stage_path: Path, copied_stage: Path, replacement: str
) -> None:
    entry = copied_stage / "installed/bridge/dist/bridge.js"
    clock = SystemClock()
    cutoff_ns = clock.monotonic_ns() + 15 * SECOND
    admission = (
        verify_pi_installation(copied_stage, cutoff_ns, clock)
        if replacement == "late"
        else None
    )
    if replacement in ("changed", "late"):
        entry.write_bytes(b"refused")
    else:
        entry.unlink()
        entry.symlink_to(stage_path / "installed/bridge/dist/bridge.js")
    check = (
        partial(verify_pi_installation, copied_stage, cutoff_ns, clock)
        if admission is None
        else partial(admission.recheck, cutoff_ns, clock)
    )

    with pytest.raises(InstallationRefused, match="pi_installation_refused"):
        check()


@pytest.mark.asyncio
@pytest.mark.parametrize("include_text", [False, True], ids=["empty", "frame-limit"])
async def test_pi_sdk_applies_prompt_append_without_changing_user_text(
    installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    include_text: bool,
) -> None:
    user_text = '/fixture-template "déjà"\nKeep this user text literal.'
    append = ""
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        if include_text:
            user_text += "u" * (MAX_PROMPT_BYTES - len(user_text.encode()))
            assert len(user_text.encode()) == MAX_PROMPT_BYTES
            append = 'Fixture configuration: "Привет"\n'
            encoded = private_pi_frame(
                gate, "prompt", text=user_text, system_prompt_append=append
            )
            append += "x" * (MAX_FRAME_BYTES - len(encoded))
            assert (
                len(
                    private_pi_frame(
                        gate, "prompt", text=user_text, system_prompt_append=append
                    )
                )
                == MAX_FRAME_BYTES
            )
        await gate.start(peer.origin)
        registration = gate.owner.registration
        await gate.key(kora_capture)
        assert peer.requests == []
        assert await gate.prompt(user_text, system_prompt_append=append) == "done"
        assert gate.owner.registration is registration
        assert await gate.release(natural=True) == 0
        gate.assert_reaped()

    (request,) = peer.requests
    assert request.authorized
    assert request.document.get("tools", []) == []
    assert request.document["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": user_text}]}
    ]
    rendered = model_system_text(request.document)
    assert "You are a coding assistant running inside pi," in rendered
    assert user_text not in rendered
    assert rendered.count("<addendum>") == int(include_text)
    if include_text:
        assert f"<addendum>\n{append}\n</addendum>" in rendered
        assert "Fixture configuration:" not in repr(kora_capture.finish())


def model_system_text(document: JsonObject) -> str:
    system = document["system"]
    assert isinstance(system, list)
    instructions: list[str] = []
    for block in system:
        assert isinstance(block, dict)
        assert block.get("type") == "text"
        text = block["text"]
        assert isinstance(text, str)
        instructions.append(text)
    return "\n".join(instructions)


def private_pi_frame(gate: PiGate, kind: str, /, **fields: str) -> bytes:
    return (
        json.dumps(
            {"kind": kind, "nonce": gate.nonce, **fields},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
        + b"\n"
    )


async def activate_private_pi_frame(
    gate: PiGate, kind: str, reply: str, /, **fields: str
) -> bytes:
    reader, writer = gate.streams
    challenge = new_operation_id()
    activate = private_pi_frame(gate, "activate", challenge=challenge)
    writer.write(private_pi_frame(gate, kind, **fields) + activate)
    async with asyncio.timeout(5):
        await writer.drain()
        response = decode_strict_json(await reader.readuntil(b"\n"), MAX_FRAME_BYTES, 1)
    assert response == {"kind": reply, "nonce": gate.nonce, "challenge": challenge}
    return activate


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason", ["credential-in-append", "frame-overflow", "user-text-overflow"]
)
async def test_pi_sdk_refuses_invalid_prompt_append(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, reason: str
) -> None:
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        user_text = PROMPT
        append = ""
        if reason == "credential-in-append":
            append = f'Fixture configuration: "{FIXTURE_KEY}"\n'
        elif reason == "frame-overflow":
            user_text = '"é"\n'
            encoded = private_pi_frame(
                gate, "prompt", text=user_text, system_prompt_append=append
            )
            newlines, remainder = divmod(MAX_FRAME_BYTES + 1 - len(encoded), 2)
            user_text += "\n" * newlines + "x" * remainder
            assert len(user_text.encode()) <= MAX_PROMPT_BYTES
            assert (
                len(private_pi_frame(gate, "prompt", text=user_text)) <= MAX_FRAME_BYTES
            )
            assert (
                len(
                    private_pi_frame(
                        gate, "prompt", text=user_text, system_prompt_append=append
                    )
                )
                == MAX_FRAME_BYTES + 1
            )
        else:
            user_text = "é" + "u" * (MAX_PROMPT_BYTES - 1)
            assert len(user_text.encode()) == MAX_PROMPT_BYTES + 1
            assert (
                len(
                    private_pi_frame(
                        gate, "prompt", text=user_text, system_prompt_append=append
                    )
                )
                < MAX_FRAME_BYTES
            )
        with pytest.raises(BridgeRefused) as refused:
            await gate.prompt(user_text, system_prompt_append=append)
        assert str(refused.value) == "pi_bridge_refused"
        assert refused.value.code == (
            "prompt" if reason == "credential-in-append" else "protocol"
        )
        await gate.release(natural=False)
        gate.assert_reaped()
    assert peer.connections == 0
    assert peer.requests == []
    assert FIXTURE_KEY not in repr(kora_capture.finish())


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["credential", "bash-prompt", "frame-overflow"])
async def test_pi_sdk_refuses_misplaced_append_at_native_boundary(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, phase: str
) -> None:
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        if phase == "bash-prompt":
            await gate.connect()
            await activate_private_pi_frame(
                gate,
                "init",
                "ready",
                origin=peer.origin,
                model=MODEL,
                profile="bash",
                cutoff=str(gate.cutoff_ns),
            )
        else:
            await gate.start(peer.origin)
        reader, writer = gate.streams
        key = kora_capture.scope.admit(FIXTURE_KEY).reveal()
        if phase == "credential":
            record = private_pi_frame(
                gate, "credential", key=key, system_prompt_append=""
            )
        else:
            await activate_private_pi_frame(
                gate, "credential", "credential_ready", key=key
            )
            append = ""
            if phase == "frame-overflow":
                encoded = private_pi_frame(
                    gate, "prompt", text=PROMPT, system_prompt_append=append
                )
                append = "x" * (MAX_FRAME_BYTES + 1 - len(encoded))
            record = private_pi_frame(
                gate, "prompt", text=PROMPT, system_prompt_append=append
            )
        writer.write(record)
        async with asyncio.timeout(5):
            await writer.drain()
            failure = decode_strict_json(
                await reader.readuntil(b"\n"), MAX_FRAME_BYTES, 1
            )
        assert isinstance(failure, dict)
        assert failure.get("kind") == "failure"
        assert failure.get("code") == "protocol"
        assert await gate.release(natural=True) == 1
        gate.assert_reaped()
    assert peer.connections == 0
    assert peer.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "record",
    [
        b"{\n",
        b"x" * MAX_FRAME_BYTES + b"\n",
        b'{"kind":"stop","nonce":"00000000000000000000000000000000"}\n',
    ],
    ids=["malformed", "oversized", "uncorrelated"],
)
async def test_pi_sdk_refuses_bad_control_before_key(
    installation: PiInstallation, tmp_path: Path, record: bytes
) -> None:
    async with model_peer() as peer, witness(installation, tmp_path) as gate:
        await gate.start(peer.origin)
        reader, writer = gate.streams

        writer.write(record)
        async with asyncio.timeout(5):
            await writer.drain()
            failure = decode_strict_json(
                await reader.readuntil(b"\n"), MAX_FRAME_BYTES, 1
            )
        result = await gate.release(natural=True)

        assert isinstance(failure, dict)
        challenge = failure.pop("challenge")
        assert isinstance(challenge, str)
        assert len(challenge) == 32
        assert failure == {"kind": "failure", "nonce": gate.nonce, "code": "protocol"}
        assert result == 1
        gate.assert_reaped()
        assert peer.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("activation", ["eof", "malformed", "stale"])
async def test_pi_sdk_refuses_unactivated_prompt(
    installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    activation: str,
) -> None:
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        reader, writer = gate.streams
        key = kora_capture.scope.admit(FIXTURE_KEY).reveal()
        activate = await activate_private_pi_frame(
            gate, "credential", "credential_ready", key=key
        )
        prompt = private_pi_frame(
            gate, "prompt", text=PROMPT, system_prompt_append='Only after "activate".\n'
        )
        proof = {"eof": b"", "malformed": b'{"kind":"activate"}\n', "stale": activate}

        writer.write(prompt + proof[activation])
        writer.write_eof()
        async with asyncio.timeout(5):
            failure = decode_strict_json(
                await reader.readuntil(b"\n"), MAX_FRAME_BYTES, 1
            )
        result = await gate.release(natural=True)

    assert isinstance(failure, dict)
    assert failure.get("code") == ("stopped" if activation == "eof" else "protocol")
    assert failure.get("kind") == "failure"
    assert peer.connections == 0
    assert peer.requests == []
    assert result == 1
    gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize("after_exit", [False, True], ids=["live-read", "after-exit"])
async def test_pi_sdk_refuses_failed_startup(
    installation: PiInstallation, tmp_path: Path, after_exit: bool
) -> None:
    async with model_peer() as peer, witness(installation, tmp_path) as gate:
        files = FixtureFiles(tmp_path)
        channel = await gate.connect()
        transport = gate.streams[1].transport
        assert isinstance(transport, asyncio.Transport)

        async def observe_refusal() -> str:
            with pytest.raises(BridgeRefused) as failure:
                await channel.initialize(peer.origin, "fixture-model-not-in-catalog")
            return failure.value.code

        if after_exit:
            async with asyncio.TaskGroup() as tasks:
                transport.pause_reading()
                try:
                    pending = tasks.create_task(observe_refusal())
                    await gate.wait_for_terminal_exit()
                finally:
                    transport.resume_reading()
            code = pending.result()
        else:
            code = await observe_refusal()
        result = await gate.release(natural=True)

        files.assert_unchanged()

    assert code == "startup"
    assert result == 1
    gate.assert_reaped()
    assert peer.requests == []
    assert not (tmp_path / "role").exists()


@pytest.mark.asyncio
async def test_pi_sdk_cutoff_after_activation_settles_original_session(
    installation: PiInstallation, tmp_path: Path
) -> None:
    clock = ReceiptWaitClock()
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, clock=clock) as gate,
    ):
        channel = await gate.connect()
        registration = gate.owner.registration
        assert registration is not None
        clock.observe(gate.cutoff_ns)
        clock.expire()
        with pytest.raises(BridgeRefused) as expired:
            await channel.initialize(peer.origin, MODEL)
        assert expired.value.code == "deadline"
        assert gate.stopped
        assert gate.owner.registration is registration
        await until(lambda: gate.closed)
        gate.assert_reaped()
        assert peer.connections == 0
        assert peer.requests == []


@pytest.mark.asyncio
async def test_pi_receipt_reports_cutoff_during_checkout_verification(
    installation: PiInstallation, tmp_path: Path
) -> None:
    clock = ReceiptWaitClock()
    revoked: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    async with witness(installation, tmp_path, clock=clock) as gate:
        await gate.connect()
        clock.observe(gate.cutoff_ns)
        clock.expire_after_next_sample()

        with pytest.raises(BridgeRefused) as failure:
            await gate.require_final_binding(revoked)
        await gate.release(natural=False)

    assert failure.value.code == "deadline"
    gate.assert_reaped()


@dataclass
class ReceiptChildWatch:
    watch: KernelChildWatch
    closed: bool = False

    @property
    def changed(self) -> asyncio.Future[None]:
        return self.watch.changed

    def close(self) -> None:
        self.watch.close()
        self.closed = True


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["natural", "stop", "deadline", "cancel"])
async def test_pi_receipt_waits_for_original_owned_exit(
    installation: PiInstallation, tmp_path: Path, ending: str
) -> None:
    clock = ReceiptWaitClock()
    revoked: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    watches: list[ReceiptChildWatch] = []
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, clock=clock) as gate,
    ):
        await gate.connect()
        registration = gate.owner.registration
        assert registration is not None
        probe, _ = native_direct_child_wait()

        def watch_original(pid: int) -> ChildWatch:
            assert pid == registration.process.pid
            watch = ReceiptChildWatch(KernelChildWatch(pid))
            watches.append(watch)
            return watch

        if probe is None:
            wait_for_binding = gate.wait_for_receipt_exit(revoked)
        else:
            assert probe.read(registration) is Readiness.NOT_READY
            wait_for_binding = gate.wait_for_final_binding(
                registration, revoked, probe, watch_original
            )
        clock.observe(gate.cutoff_ns)
        pending = asyncio.create_task(wait_for_binding)
        try:
            async with asyncio.timeout(5):
                await clock.entered.wait()
                gate.require_binding()
                assert not pending.done()
                assert len(watches) == int(probe is not None)
                assert all(not watch.closed for watch in watches)
                assert gate.owner.returncode is None

                if ending == "natural":
                    reader, writer = gate.streams
                    challenge = new_operation_id()
                    frames: tuple[JsonObject, ...] = (
                        {
                            "kind": "init",
                            "nonce": gate.nonce,
                            "origin": peer.origin,
                            "model": "fixture-model-not-in-catalog",
                        },
                        {
                            "kind": "activate",
                            "nonce": gate.nonce,
                            "challenge": challenge,
                        },
                    )
                    writer.write(
                        b"".join(canonical_bytes(frame) + b"\n" for frame in frames)
                    )
                    await writer.drain()
                    failure_frame = decode_strict_json(
                        await reader.readline(), MAX_FRAME_BYTES, 1
                    )
                    assert failure_frame == {
                        "kind": "failure",
                        "nonce": gate.nonce,
                        "challenge": challenge,
                        "code": "startup",
                    }
                    await pending
                elif ending == "cancel":
                    assert all(not watch.changed.done() for watch in watches)
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                    gate.require_binding()
                    assert all(
                        watch.closed and watch.changed.cancelled() for watch in watches
                    )
                else:
                    if ending == "stop":
                        revoked.set_result(None)
                        gate.stop()
                    else:
                        clock.expire()
                    with pytest.raises(BridgeRefused) as failure:
                        await pending
                    assert failure.value.code == (
                        "closed" if ending == "stop" else "deadline"
                    )
        finally:
            if not pending.done():
                await cancel_task(pending)

        assert gate.owner.registration == registration
        if ending != "stop":
            assert gate.owner.returncode is None
        assert all(watch.closed and watch.changed.done() for watch in watches)
        exit_status = await gate.release(natural=ending == "natural")

    if ending == "natural":
        assert exit_status == 1
    assert peer.requests == []
    gate.assert_reaped()
    assert not (tmp_path / "role").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_key", [False, True], ids=["before-key", "before-prompt"])
async def test_pi_sdk_stop_fences_admission(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, with_key: bool
) -> None:
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        if with_key:
            await gate.key(kora_capture)
        action = (
            partial(gate.prompt, PROMPT)
            if with_key
            else partial(gate.key, kora_capture)
        )

        gate.stop()
        assert not gate.owner.closed
        with pytest.raises(BridgeRefused, match="pi_bridge_refused") as failure:
            await action()
        await gate.release(natural=False)

    assert failure.value.code == "stopped"
    gate.assert_reaped()
    assert peer.requests == []


class PiCleanupClock(StepClock):
    def __init__(self) -> None:
        super().__init__()
        self._real_start_ns: int | None = None

    def run_remaining_cleanup_in_real_time(self) -> None:
        if self._real_start_ns is None:
            self.advance(PROCESS_CLEANUP_NS)
            self._real_start_ns = time.monotonic_ns()

    def monotonic_ns(self) -> int:
        current = super().monotonic_ns()
        if self._real_start_ns is not None:
            current += time.monotonic_ns() - self._real_start_ns
        return current

    async def sleep_until(self, deadline_ns: int) -> None:
        if self._real_start_ns is None:
            await super().sleep_until(deadline_ns)
        else:
            while (remaining := deadline_ns - self.monotonic_ns()) > 0:
                await asyncio.sleep(remaining / SECOND)


def kill_unreleased_gate(gate: PiGate) -> None:
    if isinstance(gate.clock, PiCleanupClock):
        gate.clock.run_remaining_cleanup_in_real_time()
    if not gate.owner.closed:
        gate.owner.signal(
            signal.SIGKILL, gate.clock.monotonic_ns() + PROCESS_CLEANUP_NS
        )


@asynccontextmanager
async def paused_pi_gate(gate: PiGate) -> AsyncGenerator[None]:
    try:
        pid = gate.pid
        gate.require_binding()
        deadline = time.monotonic() + 5

        def observe_stop() -> bool:
            remaining = deadline - time.monotonic()
            assert remaining > 0
            gate.require_binding()
            state = subprocess.run(
                ("/bin/ps", "-p", str(pid), "-o", "state="),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=True,
                timeout=remaining,
            )
            gate.require_binding()
            return state.stdout.strip().startswith("T")

        os.kill(pid, signal.SIGSTOP)
        async with asyncio.timeout(5):
            await until(observe_stop)
        yield
    finally:
        if not gate.closed:
            kill_unreleased_gate(gate)


@pytest.mark.asyncio
async def test_pi_sdk_stop_escalates_while_natural_release_is_pending(
    installation: PiInstallation, tmp_path: Path
) -> None:
    clock = PiCleanupClock()
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, clock=clock) as gate,
    ):
        await gate.start(peer.origin)
        registration = gate.owner.registration
        async with paused_pi_gate(gate), asyncio.TaskGroup() as tasks:
            settling = tasks.create_task(gate.release(natural=True))
            try:
                await until(
                    lambda: (
                        gate.stopped
                        and any(not waiter.done() for _, waiter in clock.sleepers)
                    )
                )
                assert not settling.done()
                clock.advance(PROCESS_CLEANUP_NS - SECOND)
                gate.stop()
                await until(
                    lambda: any(
                        deadline > clock.monotonic_ns() and not waiter.done()
                        for deadline, waiter in clock.sleepers
                    )
                )
                clock.advance(2 * SECOND)
                await until(settling.done)
            finally:
                if not settling.done():
                    kill_unreleased_gate(gate)
        assert settling.result() == -signal.SIGKILL
        assert gate.owner.registration is registration
        assert peer.requests == []
        gate.assert_reaped()


@pytest.mark.asyncio
async def test_pi_sdk_retries_observation_after_original_release_timeout(
    installation: PiInstallation, tmp_path: Path
) -> None:
    clock = PiCleanupClock()
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, clock=clock) as gate,
    ):
        await gate.start(peer.origin)
        registration = gate.owner.registration

        async def expire_original_release() -> None:
            with pytest.raises(ChannelError) as timed_out:
                await gate.release(natural=False)
            assert timed_out.value.reason is ChannelFailure.DEADLINE

        async with paused_pi_gate(gate):
            async with asyncio.TaskGroup() as tasks:
                expired = tasks.create_task(expire_original_release())
                try:
                    await until(
                        lambda: any(not waiter.done() for _, waiter in clock.sleepers)
                    )
                    clock.advance(PROCESS_CLEANUP_NS)
                    await until(expired.done)
                finally:
                    if not expired.done():
                        kill_unreleased_gate(gate)
            assert not gate.closed
            assert gate.owner.registration is registration
            async with asyncio.timeout(5):
                await gate.owner.wait_exit(clock.monotonic_ns() + PROCESS_CLEANUP_NS)
            async with asyncio.TaskGroup() as tasks:
                release = tasks.create_task(gate.release(natural=False))
                try:
                    await until(release.done)
                finally:
                    if not release.done():
                        kill_unreleased_gate(gate)
            assert release.result() == -signal.SIGKILL
        gate.assert_reaped()
        assert peer.requests == []


@pytest.mark.asyncio
async def test_pi_sdk_lost_terminal_keeps_original_process_owner(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    send_response = asyncio.Event()
    async with (
        model_peer(response_gate=send_response) as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        prompt = asyncio.create_task(gate.prompt(PROMPT))
        async with asyncio.timeout(5):
            await peer.received.wait()

        gate.stop()
        send_response.set()
        with pytest.raises(BridgeRefused) as failure:
            await prompt
        await gate.release(natural=False)

    assert failure.value.code == "closed"
    gate.assert_reaped()
    assert len(peer.requests) == 1


@pytest.mark.asyncio
async def test_pi_sdk_refuses_terminal_after_checkout_replacement(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    send_response = asyncio.Event()
    async with (
        model_peer(response_gate=send_response) as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        pending = asyncio.create_task(gate.prompt(PROMPT))
        async with asyncio.timeout(5):
            await peer.received.wait()

        original = gate.checkout.path
        original.rename(original.with_name("previous-checkout"))
        original.mkdir()
        send_response.set()
        with pytest.raises(BoundCheckoutError):
            await pending
        result = await gate.release(natural=True)

    assert len(peer.requests) == 1
    assert peer.requests[0].authorized
    assert result == 0
    (row,), usage = gate.usage()
    assert row.input_tokens == 12
    assert row.output_tokens == 4
    assert usage.completeness == "partial"
    assert usage.observation_gap
    gate.assert_reaped()


@pytest.mark.asyncio
async def test_pi_sdk_abrupt_exit_leaves_no_fixture_files(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    async with (
        model_peer(hold=True) as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        files = FixtureFiles(tmp_path)
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        prompt = asyncio.create_task(gate.prompt(PROMPT))
        async with asyncio.timeout(5):
            await peer.received.wait()
        assert len(peer.requests) == 1
        assert peer.requests[0].authorized
        gate.require_binding()

        os.kill(gate.pid, signal.SIGKILL)
        with pytest.raises(BridgeRefused) as failure:
            await prompt
        result = await gate.release(natural=True)

        assert failure.value.code == "closed"
        assert result == -signal.SIGKILL
        files.assert_unchanged()
        assert FIXTURE_KEY not in repr(kora_capture.finish())
        gate.assert_reaped()
        assert len(peer.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("expire", [False, True], ids=["stop", "cutoff"])
async def test_pi_bridge_closes_with_pending_control_write(
    kora_capture: Capture, expire: bool
) -> None:
    clock = StepClock()
    async with prepared_channel(kora_capture, clock) as (channel, _, peer, _):
        peer_reader, peer_writer = peer
        transport = peer_writer.transport
        assert isinstance(transport, asyncio.Transport)
        transport.pause_reading()
        pending = asyncio.create_task(channel.prompt("x" * 32_768))
        async with asyncio.timeout(5):
            await clock.waiting.wait()

        if expire:
            clock.advance(5 * SECOND)
        else:
            channel.revoke()
        with pytest.raises(BridgeRefused) as failure:
            await pending
        transport.resume_reading()
        async with asyncio.timeout(5):
            partial_frame = await peer_reader.read()

    assert failure.value.code == ("deadline" if expire else "closed")
    assert partial_frame.startswith(b'{"kind":"prompt"')
    assert b"\n" not in partial_frame


@pytest.mark.asyncio
async def test_pi_bridge_refuses_resumed_write_after_checkout_replacement(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    clock = StepClock()
    async with (
        model_peer() as model,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(model.origin)
        async with prepared_channel(
            kora_capture, clock, gate.require_binding, gate.recheck_installation
        ) as (channel, _, peer, _):
            transport = peer[1].transport
            assert isinstance(transport, asyncio.Transport)
            transport.pause_reading()
            pending = asyncio.create_task(channel.prompt("x" * 32_768))
            async with asyncio.timeout(5):
                await clock.waiting.wait()

            original = gate.checkout.path
            original.rename(original.with_name("previous-checkout"))
            original.mkdir()
            transport.resume_reading()
            with pytest.raises(BoundCheckoutError):
                await pending
            async with asyncio.timeout(5):
                partial_frame = await peer[0].read()
        await gate.release(natural=False)

    assert partial_frame.startswith(b'{"kind":"prompt"')
    assert b"\n" not in partial_frame
    assert model.requests == []
    gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["closed", "deadline"])
@pytest.mark.parametrize(
    "buffered", ["terminal", "malformed", "oversized", "incomplete"]
)
async def test_pi_bridge_preserves_stop_cause_for_buffered_reply(
    kora_capture: Capture,
    stop: str,
    buffered: str,
) -> None:
    clock = StepClock()
    async with prepared_channel(kora_capture, clock) as (
        channel,
        reader,
        peer,
        _,
    ):
        pending = asyncio.create_task(channel.prompt(PROMPT))
        async with asyncio.timeout(5):
            challenge = await control_challenge(peer[0], "prompt")
        with pytest.raises(BridgeRefused) as duplicate:
            await channel.prompt(PROMPT)

        payload = {
            "terminal": bridge_reply("terminal", challenge),
            "malformed": b"{\n",
            "oversized": b"x" * (MAX_FRAME_BYTES + 1),
            "incomplete": b"{",
        }[buffered]
        reader.feed_data(payload)
        if buffered == "incomplete":
            reader.feed_eof()
        if stop == "closed":
            channel.revoke()
        else:
            clock.advance(5 * SECOND)
        with pytest.raises(BridgeRefused) as stopped:
            await pending

    assert duplicate.value.code == "protocol"
    assert stopped.value.code == stop


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["stop", "deadline", "cancel"])
async def test_pi_bridge_interrupts_pending_final_binding(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, ending: str
) -> None:
    clock = StepClock()
    receipt_started, receipt_settled = asyncio.Event(), asyncio.Event()
    cutoff_ns = clock.monotonic_ns() + 5 * SECOND
    async with (
        model_peer() as model,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(model.origin)

        async def hold_receipt(revoked: asyncio.Future[None]) -> None:
            gate.require_binding()
            receipt_started.set()
            try:
                if ending == "deadline":
                    await clock.sleep_until(cutoff_ns)
                else:
                    await asyncio.shield(revoked)
            finally:
                receipt_settled.set()

        async with prepared_channel(
            kora_capture, clock, require_final_binding=hold_receipt
        ) as (channel, _, peer, _):
            async with asyncio.timeout(5):
                pending = asyncio.create_task(channel.prompt(PROMPT))
                challenge = await control_challenge(peer[0], "prompt")
                peer[1].write(bridge_reply("terminal", challenge))
                await peer[1].drain()
                peer[1].write_eof()
                await receipt_started.wait()

                if ending == "cancel":
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                else:
                    if ending == "deadline":
                        clock.advance(5 * SECOND)
                    else:
                        channel.revoke()
                    with pytest.raises(BridgeRefused) as failure:
                        await pending
                    assert failure.value.code == (
                        "deadline" if ending == "deadline" else "closed"
                    )
                assert await peer[0].read() == b""
        await gate.release(natural=False)

    assert receipt_settled.is_set()
    assert model.requests == []
    gate.assert_reaped()


class ReadTimerLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        super().__init__()
        self.offset: float = 0.0

    def time(self) -> float:
        return super().time() + self.offset


@pytest.mark.parametrize("revoked", [False, True], ids=["deadline", "revoked"])
def test_pi_bridge_read_timer_preserves_latched_stop(
    kora_capture: Capture,
    revoked: bool,
) -> None:
    loop = ReadTimerLoop()

    async def exercise() -> str:
        async with prepared_channel(kora_capture, StepClock()) as (channel, _, peer, _):

            def expire_read_timer() -> None:
                if revoked:
                    channel.revoke()
                loop.offset = 6.0

            pending = loop.create_task(channel.prompt(PROMPT))
            loop.call_soon(expire_read_timer)
            with pytest.raises(BridgeRefused) as stopped:
                await pending
            async with asyncio.timeout(5):
                await control_challenge(peer[0], "prompt")
            return stopped.value.code

    with asyncio.Runner(loop_factory=lambda: loop) as runner:
        cause = runner.run(exercise())

    assert cause == ("closed" if revoked else "deadline")


@pytest.mark.asyncio
async def test_pi_bridge_refuses_unsolicited_terminal(kora_capture: Capture) -> None:
    async with prepared_channel(kora_capture, StepClock()) as (channel, _, peer, key):
        peer[1].write(bridge_reply("terminal", key))
        await peer[1].drain()

        with pytest.raises(BridgeRefused) as failure:
            await channel.prompt(PROMPT)

    assert failure.value.code == "protocol"


@pytest.mark.asyncio
async def test_pi_bridge_holds_activation_until_prompt_data_completes(
    kora_capture: Capture,
) -> None:
    clock = StepClock()
    refresh_entered, refresh_release = asyncio.Event(), asyncio.Event()

    async def hold_refresh() -> None:
        refresh_entered.set()
        await refresh_release.wait()

    async with prepared_channel(
        kora_capture, clock, recheck_installation=hold_refresh
    ) as (
        channel,
        _,
        peer,
        prior_challenge,
    ):
        peer_reader, peer_writer = peer
        transport = peer_writer.transport
        assert isinstance(transport, asyncio.Transport)
        transport.pause_reading()
        pending = asyncio.create_task(channel.prompt("x" * 32_768))
        try:
            async with asyncio.timeout(5):
                await clock.waiting.wait()
                transport.resume_reading()
                partial_frame = await peer_reader.readexactly(1024)
                await refresh_entered.wait()

                peer_writer.write(bridge_reply("terminal", prior_challenge))
                await peer_writer.drain()
        finally:
            refresh_release.set()
        with pytest.raises(BridgeRefused) as failure:
            await pending

    assert partial_frame.startswith(b'{"kind":"prompt"')
    assert b"challenge" not in partial_frame
    assert b"\n" not in partial_frame
    assert failure.value.code == "protocol"


async def assert_unadmitted_terminal_refused(gate: PiGate) -> None:
    async def assert_prompt_refused() -> None:
        with pytest.raises(BridgeRefused) as failure:
            await gate.prompt(PROMPT)
        assert failure.value.code == "prompt"

    if sys.platform != "darwin":
        await assert_prompt_refused()
        return

    transport = gate.streams[1].transport
    assert isinstance(transport, asyncio.Transport)
    async with asyncio.TaskGroup() as tasks:
        transport.pause_reading()
        try:
            tasks.create_task(assert_prompt_refused())
            await gate.wait_for_terminal_exit()
        finally:
            transport.resume_reading()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reported_model", "reported_stop"),
    [("different-physical-model", "end_turn"), ("", "end_turn"), (MODEL, "pause_turn")],
    ids=["changed-model", "empty-model", "incomplete-turn"],
)
async def test_pi_sdk_refuses_unadmitted_terminal(
    installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    reported_model: str,
    reported_stop: str,
) -> None:
    async with (
        model_peer(reported_model=reported_model, reported_stop=reported_stop) as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        await assert_unadmitted_terminal_refused(gate)
        result = await gate.release(natural=True)

    assert result == 1
    assert len(peer.requests) == 1
    gate.assert_reaped()
    rows, coverage = gate.usage()
    assert coverage.observation_gap
    if reported_model != MODEL:
        assert coverage.completeness == "unavailable"
        assert coverage.observed_at is None
        assert not rows
    else:
        (row,) = rows
        assert row.output_tokens == 1
        assert row.model == MODEL
        assert coverage.completeness == "partial"


@pytest.mark.asyncio
async def test_pi_sdk_stops_during_partial_credential_frame(
    installation: PiInstallation, tmp_path: Path
) -> None:
    async with model_peer() as peer, witness(installation, tmp_path) as gate:
        await gate.start(peer.origin)
        reader, writer = gate.streams
        prefix = f'{{"kind":"credential","nonce":"{gate.nonce}","key":"synthetic'

        writer.write(prefix.encode())
        await writer.drain()
        await gate.release(natural=False)

        assert await reader.read() == b""
        assert peer.requests == []
        gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize("paused_gate", [False, True], ids=["live", "os-paused"])
async def test_pi_sdk_cancellation_during_startup_reaps(
    installation: PiInstallation, tmp_path: Path, paused_gate: bool
) -> None:
    started, activate = asyncio.Event(), asyncio.Event()
    async with model_peer() as peer, witness(installation, tmp_path) as gate:
        pending = asyncio.create_task(
            gate.start(peer.origin, barrier=(started, activate))
        )
        async with asyncio.timeout(5):
            await started.wait()

        async with paused_pi_gate(gate) if paused_gate else nullcontext():
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert gate.stopped
            activate.set()
            with pytest.raises(BridgeRefused) as refused:
                await gate.start(peer.origin)
            assert refused.value.code == "stopped"
            status = await gate.release(natural=False)
            if paused_gate:
                assert status in (-signal.SIGTERM, -signal.SIGKILL)

    assert peer.requests == []
    gate.assert_reaped()


class HeldInstallationClock(SystemClock):
    def __init__(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.entered = asyncio.Event()
        self.resume = threading.Event()
        self._samples_until_walk = 0

    def hold_next_scan(self) -> None:
        self._samples_until_walk = 2

    def monotonic_ns(self) -> int:
        if self._samples_until_walk:
            self._samples_until_walk -= 1
            if self._samples_until_walk == 0:
                self._loop.call_soon_threadsafe(self.entered.set)
                assert self.resume.wait(12)
        return super().monotonic_ns()


@pytest.mark.asyncio
async def test_pi_sdk_cancellation_joins_entered_installation_scan(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    scan_clock = HeldInstallationClock()
    role = tmp_path / "role"
    acquired: asyncio.Future[PiGate] = asyncio.get_running_loop().create_future()
    async with model_peer() as peer:

        async def run_witness() -> None:
            async with witness(
                installation, tmp_path, capture=kora_capture, scan_clock=scan_clock
            ) as gate:
                await gate.start(peer.origin)
                await gate.key(kora_capture)
                acquired.set_result(gate)
                scan_clock.hold_next_scan()
                await gate.prompt(PROMPT)

        async with asyncio.TaskGroup() as tasks:
            pending = tasks.create_task(run_witness())
            try:
                async with asyncio.timeout(5):
                    gate = await acquired
                    await scan_clock.entered.wait()

                registration = gate.owner.registration
                assert registration is not None
                registered = kora_capture.scope.registered_count()
                assert registered > 0
                pending.cancel()
                await gate.owner.wait_exit(gate.clock.monotonic_ns() + 4 * SECOND)
                await gate.clock.sleep_until(
                    gate.clock.monotonic_ns() + PROCESS_CLEANUP_NS
                )
                assert gate.stopped
                assert not gate.owner.closed
                assert gate.owner.registration is registration
                assert role.is_dir()
                assert not gate.closed
                assert not kora_capture.scope.released
                assert kora_capture.scope.registered_count() == registered
                assert peer.requests == []
                assert not pending.done()
                pending.cancel()
            finally:
                scan_clock.resume.set()
            with pytest.raises(asyncio.CancelledError):
                await pending

    assert kora_capture.scope.registered_count() == registered
    kora_capture.finish()
    assert kora_capture.scope.registered_count() == 0
    assert peer.requests == []
    assert not role.exists()
    gate.assert_reaped()


@pytest.mark.asyncio
async def test_pi_sdk_rechecks_installation_before_activation(
    copied_stage: Path, tmp_path: Path, kora_capture: Capture
) -> None:
    root = tmp_path.resolve()
    prepared, activate = asyncio.Event(), asyncio.Event()
    clock = SystemClock()
    saved = verify_pi_installation(
        copied_stage, clock.monotonic_ns() + 15 * SECOND, clock
    )
    async with (
        model_peer() as peer,
        witness(saved, root / "attempt", capture=kora_capture) as gate,
    ):
        pending = asyncio.create_task(
            gate.start(peer.origin, barrier=(prepared, activate))
        )
        async with asyncio.timeout(5):
            await prepared.wait()

        saved.bridge.write_bytes(b"changed")
        activate.set()
        with pytest.raises(InstallationRefused):
            await pending
        await gate.release(natural=False)

    assert kora_capture.scope.registered_count() == 0
    assert peer.requests == []
    gate.assert_reaped()


@pytest.mark.asyncio
async def test_pi_sdk_refuses_oauth_shape(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        key = "fixture-sk-ant-oat-shape"

        with pytest.raises(BridgeRefused) as failure:
            await gate.key(kora_capture, key)
        await gate.release(natural=True)

    assert failure.value.code == "credential"
    assert peer.requests == []
    assert key not in repr(kora_capture.finish())
    gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fallback", [False, True], ids=["changed-bytes", "ancestor-module"]
)
async def test_pi_sdk_rechecks_staged_authority_before_key(
    copied_stage: Path, tmp_path: Path, kora_capture: Capture, fallback: bool
) -> None:
    root = tmp_path.resolve()
    clock = SystemClock()
    saved = verify_pi_installation(
        copied_stage, clock.monotonic_ns() + 15 * SECOND, clock
    )
    async with (
        model_peer() as peer,
        witness(saved, root / "attempt", capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        if fallback:
            (root / "node_modules").mkdir()
        else:
            saved.bridge.write_text("changed")

        with pytest.raises(InstallationRefused):
            await gate.key(kora_capture)
        await gate.release(natural=False)

    assert kora_capture.scope.registered_count() == 0
    assert peer.requests == []
    gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize("bash", [False, True], ids=["one-response", "continued"])
async def test_pi_usage_preserves_attributed_counts_and_order(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, bash: bool
) -> None:
    second = usage_stream(
        end_stream(MODEL),
        b'{"input_tokens":0,"cache_creation_input_tokens":7,"output_tokens":4,'
        b'"cache_creation":{"ephemeral_5m_input_tokens":7,"ephemeral_1h_input_tokens":0}}',
        b'{"input_tokens":null,"output_tokens":4,"output_tokens_details":{"thinking_tokens":0}}',
    )
    first = usage_stream(
        requested_bash("printf once > effects"),
        b'{"input_tokens":8,"cache_read_input_tokens":0,"cache_creation_input_tokens":3,'
        b'"cache_creation":{"ephemeral_5m_input_tokens":1,"ephemeral_1h_input_tokens":2}}',
        b'{"output_tokens":24,"output_tokens_details":{"thinking_tokens":1}}',
    )
    async with model_peer(responses=(first, second) if bash else (second,)) as peer:
        if bash:
            peer.continuation_gate = asyncio.Event()
            async with bash_witness(installation, tmp_path, kora_capture) as owner:
                gate = owner.gate
                await gate.start(peer.origin)
                await gate.key(kora_capture)
                prompt = asyncio.create_task(gate.prompt(PROMPT))
                try:
                    async with asyncio.timeout(5):
                        await peer.continuing.wait()
                        (initial,), live = gate.usage()
                        assert initial.observation_id == f"pi-{gate.nonce}-1-1"
                        assert initial.observation_sequence == 1
                        assert initial.input_tokens == 8
                        assert initial.output_tokens == 24
                        assert initial.cached_input_tokens == 0
                        assert "cached_input_tokens" in initial.known_token_fields
                        assert live.completeness == initial.completeness == "partial"
                        peer.continuation_gate.set()
                        assert await prompt == "done"
                finally:
                    if not prompt.done():
                        await cancel_task(prompt)
                (provisional,), live = gate.usage()
                assert live.completeness == provisional.completeness == "partial"
                assert await gate.release(natural=True) == 0
                assert owner.dispatches == 1
                assert (gate.checkout.path / "effects").read_text() == "once"
        else:
            async with witness(installation, tmp_path, capture=kora_capture) as gate:
                await gate.start(peer.origin)
                await gate.key(kora_capture)
                assert await gate.prompt(PROMPT) == "done"
                (provisional,), live = gate.usage()
                assert live.completeness == provisional.completeness == "partial"
                assert await gate.release(natural=True) == 0
    gate.assert_reaped()
    (row,), final = gate.usage()
    assert gate.usage()[1] is final
    assert row.completeness == final.completeness == "complete"
    assert not final.attribution_gap
    assert not final.observation_gap
    assert final.observation_sequence != live.observation_sequence
    assert row.observed_at == live.observed_at == final.observed_at
    assert row.basis == "price_table"
    assert row.billing_class == "api_key"
    assert row.reported_usd is None
    assert row.model == MODEL
    assert provisional.observation_id == f"pi-{gate.nonce}-{2 if bash else 1}-1"
    assert provisional.observation_sequence == (4 if bash else 1)
    assert row.observation_id == f"pi-{gate.nonce}-{2 if bash else 1}-settled"
    assert row.observation_sequence == (7 if bash else 6)
    assert gate.usage()[0] == (row,)
    assert row.input_tokens == (8 if bash else 0)
    assert row.output_tokens == (28 if bash else 4)
    assert row.reasoning_tokens == (1 if bash else 0)
    assert row.cache_creation_tokens == (10 if bash else 7)
    assert row.cached_input_tokens == 0
    assert row.known_token_fields == {
        "input_tokens",
        "output_tokens",
        "reasoning_tokens",
        "cache_creation_tokens",
    }
    assert row.cache_creation_by_ttl == (
        {"5m": 8, "1h": 2} if bash else {"5m": 7, "1h": 0}
    )
    assert len(peer.requests) == (2 if bash else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("seen", [False, True], ids=["before-usage", "after-usage"])
async def test_pi_usage_preserves_partial_and_unavailable_evidence(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, seen: bool
) -> None:
    start = end_stream(MODEL).split(b"\n\n", 1)[0] + b"\n\n"
    async with (
        model_peer(hold=True, response_prefix=start if seen else b"") as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        registration = gate.owner.registration
        prompt = asyncio.create_task(gate.prompt(PROMPT))
        try:
            async with asyncio.timeout(5):
                await peer.responding.wait()
                if seen:
                    await until(lambda: bool(gate.usage()[0]))
                before, coverage = gate.usage()
                assert len(before) == int(seen)
                assert not coverage.observation_gap
                if seen:
                    assert before[0].input_tokens == 12
                    assert before[0].output_tokens == 1
                    assert before[0].observation_sequence == 0
                    assert coverage.completeness == "partial"
                gate.stop()
                with pytest.raises(BridgeRefused) as stopped:
                    await prompt
        finally:
            if not prompt.done():
                await cancel_task(prompt)
        assert stopped.value.code == "closed"
        assert gate.owner.registration == registration
        await gate.release(natural=False)
        gate.assert_reaped()
        after, dropped = gate.usage()
        assert before == after
        assert dropped.observation_gap
        assert not dropped.attribution_gap
        assert dropped.observed_at == coverage.observed_at
        assert dropped.completeness == ("partial" if seen else "unavailable")
        assert dropped.observation_id is not None
        assert dropped.observation_sequence != coverage.observation_sequence
        assert gate.channel is not None
        with pytest.raises(BridgeRefused):
            await gate.channel.prompt(PROMPT)
        assert gate.usage()[1] is dropped


@pytest.mark.asyncio
@pytest.mark.parametrize("with_usage", [False, True])
async def test_pi_usage_checks_terminal_binding_after_eof(
    kora_capture: Capture, with_usage: bool
) -> None:
    verified = asyncio.Event()

    async def final_binding(_revoked: asyncio.Future[None]) -> None:
        assert reader.at_eof()
        verified.set()

    async with prepared_channel(
        kora_capture, SystemClock(), require_final_binding=final_binding
    ) as (channel, reader, peer, _):
        assert isinstance(reader, StdioReader)
        async with asyncio.TaskGroup() as tasks, asyncio.timeout(5):
            prompt = tasks.create_task(channel.prompt(PROMPT))
            challenge = await control_challenge(peer[0], "prompt")
            usage = (
                usage_wire(challenge, input_tokens=7)
                + usage_wire(challenge, stage="delta", output_tokens=4)
                + usage_wire(challenge, stage="end")
            )
            frames = (usage if with_usage else b"") + bridge_reply(
                "terminal", challenge
            )
            expected_bytes = reader.received + len(frames)
            peer[1].write(frames)
            await until(lambda: reader.received == expected_bytes)
            assert not verified.is_set()
            assert not prompt.done()
            peer[1].write_eof()
            assert await prompt == "done"
            assert verified.is_set()
            rows, coverage = channel.usage_snapshot()
            assert len(rows) == int(with_usage)
            assert coverage.completeness == ("partial" if with_usage else "unavailable")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "model",
        "response",
        "nonce",
        "challenge",
        "duplicate",
        "oversized",
        "closed",
        "duplicate-terminal",
        "counts",
        "empty",
    ],
)
async def test_pi_usage_refuses_unbound_wire_observations(
    kora_capture: Capture, case: str
) -> None:
    async with prepared_channel(kora_capture, SystemClock()) as (channel, _, peer, _):
        prompt = asyncio.create_task(channel.prompt(PROMPT))
        async with asyncio.timeout(5):
            challenge = await control_challenge(peer[0], "prompt")
            empty = case == "empty"
            peer[1].write(
                usage_wire(challenge, observed_at=None)
                if empty
                else usage_wire(challenge, input_tokens=7, output_tokens=4)
            )
            if case == "closed":
                peer[1].write_eof()
            else:
                updates: dict[str, JsonObject] = {
                    "model": {"model": "other-model"},
                    "response": {"response": 2},
                    "nonce": {"nonce": "f" * 32},
                    "challenge": {"challenge": "f" * 32},
                    "duplicate": {"stage": "start", "input_tokens": 200},
                    "oversized": {"output_tokens": "x" * MAX_USAGE_BYTES},
                    "counts": {
                        "input_tokens": 2,
                        "output_tokens": 4.1,
                        "reasoning_tokens": True,
                        "cached_input_tokens": 0,
                    },
                    "empty": {"observed_at": None},
                }
                fields: JsonObject = {"stage": "delta", "output_tokens": 5}
                fields.update(updates.get(case, {}))
                if empty:
                    del fields["output_tokens"]
                peer[1].write(usage_wire(challenge, **fields))
                peer[1].write(
                    usage_wire(
                        challenge,
                        stage="end",
                        **updates.get("empty", {}) if empty else {},
                    )
                )
                peer[1].write(bridge_reply("terminal", challenge))
                if case == "duplicate-terminal":
                    peer[1].write(bridge_reply("terminal", challenge))
                peer[1].write_eof()
            if case in ("empty", "counts"):
                assert await prompt == "done"
            else:
                with pytest.raises(BridgeRefused) as refused:
                    await prompt
                assert refused.value.code == (
                    "closed" if case == "closed" else "protocol"
                )
        rows, coverage = channel.usage_snapshot()
        assert coverage.observation_gap
        assert not coverage.attribution_gap
        if empty:
            assert not rows
            assert coverage.completeness == "unavailable"
            assert coverage.observed_at is None
            assert coverage.observation_id is not None
        else:
            (row,) = rows
            assert row.input_tokens == 7
            assert row.output_tokens == (5 if case == "duplicate-terminal" else 4)
            assert coverage.completeness == row.completeness == "partial"
            assert row.known_token_fields == (
                {"input_tokens", "output_tokens", "cached_input_tokens"}
                if case == "counts"
                else {"input_tokens", "output_tokens"}
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("valid_output", [False, True])
async def test_pi_usage_preserves_revisions_and_refuses_unbound_cache_split(
    kora_capture: Capture, valid_output: bool
) -> None:
    earlier = "2026-11-28T10:11:12.123Z"
    later = "2026-11-28T10:11:12.456Z"
    async with prepared_channel(kora_capture, SystemClock()) as (channel, _, peer, _):
        async with asyncio.TaskGroup() as tasks, asyncio.timeout(5):
            prompt = tasks.create_task(channel.prompt(PROMPT))
            challenge = await control_challenge(peer[0], "prompt")
            peer[1].write(
                usage_wire(
                    challenge, input_tokens=7, output_tokens=4, cache_creation_tokens=2
                )
            )
            await until(lambda: bool(channel.usage_snapshot()[0]))
            (before,), first = channel.usage_snapshot()
            assert not first.observation_gap
            assert (
                before.observed_at.isoformat(timespec="milliseconds").replace(
                    "+00:00", "Z"
                )
                == earlier
            )
            peer[1].write(
                usage_wire(
                    challenge,
                    stage="delta",
                    observed_at=later,
                    cache_creation_tokens=1,
                    cache_5m=1,
                    cache_1h=1,
                    output_tokens=8 if valid_output else 1,
                )
                + usage_wire(
                    challenge,
                    stage="end",
                    observed_at=later if valid_output else earlier,
                )
                + bridge_reply("terminal", challenge)
            )
            peer[1].write_eof()
            assert await prompt == "done"
        (row,), coverage = channel.usage_snapshot()
        assert row.cache_creation_tokens == 2
        assert row.cache_creation_by_ttl is None
        assert row.completeness == coverage.completeness == "partial"
        assert coverage.observation_gap
        if valid_output:
            assert row.output_tokens == 8
            assert row.observation_sequence > before.observation_sequence
            assert row.observation_id != before.observation_id
            assert row.observed_at > before.observed_at
        else:
            assert row == before
        assert coverage.observed_at == row.observed_at


@pytest.mark.asyncio
async def test_pi_usage_refuses_unbound_and_overflowing_observations(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    liable_output = str(MAX_TOKEN - 1).encode()
    stderr_marker = "pi-usage-stderr-marker"
    command = f"printf once > effects; printf {stderr_marker} >&2"
    first = usage_stream(
        requested_bash(command),
        b'{"input_tokens":7,"cache_read_input_tokens":1,"cache_creation_input_tokens":2,"output_tokens":1}',
        b'{"output_tokens":'
        + liable_output
        + b',"input_tokens":2,"cache_creation_input_tokens":1,'
        b'"cache_creation":{"ephemeral_5m_input_tokens":1,"ephemeral_1h_input_tokens":1}}',
    )
    second = usage_stream(
        end_stream(MODEL),
        b'{"input_tokens":1e0,"cache_read_input_tokens":0,'
        b'"cache_creation_input_tokens":1.00000000000000001,"output_tokens":2}',
        b'{"input_tokens":-0,"cache_read_input_tokens":2,"cache_creation_input_tokens":true,'
        b'"output_tokens":2,"output_tokens_details":{"thinking_tokens":1.0}}',
    )
    async with (
        model_peer(responses=(first, second)) as peer,
        bash_witness(installation, tmp_path, kora_capture) as qualification,
    ):
        gate = qualification.gate
        peer.continuation_gate = asyncio.Event()
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        async with asyncio.TaskGroup() as tasks, asyncio.timeout(5):
            prompt = tasks.create_task(gate.prompt(PROMPT))
            await peer.continuing.wait()
            (original,), original_coverage = gate.usage()
            assert original.cache_creation_tokens == 2
            assert original.cache_creation_by_ttl is None
            assert original_coverage.observation_gap
            peer.continuation_gate.set()
            assert await prompt == "done"
        assert await gate.release(natural=True) == 0
    gate.assert_reaped()
    (row,), coverage = gate.usage()
    assert qualification.dispatches == 1
    assert len(peer.requests) == 2
    assert row.input_tokens == 7
    assert row.output_tokens == MAX_TOKEN - 1
    assert row.cached_input_tokens == 3
    assert row.cache_creation_tokens == 2
    assert row.reasoning_tokens == 0
    assert row.known_token_fields == {"cached_input_tokens"}
    assert row.observation_sequence == 4
    assert coverage.completeness == row.completeness == "partial"
    assert coverage.observation_gap
    assert not coverage.attribution_gap
    diagnostics = kora_capture.finish()
    assert any(
        record.get("event") == "runtime.local.scoped_shell" for record in diagnostics
    )
    encoded = json.dumps(diagnostics)
    for private in (
        FIXTURE_KEY,
        PROMPT,
        command,
        stderr_marker,
        str(gate.checkout.path),
        "1.00000000000000001",
    ):
        assert private not in encoded


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    ["", '{"answer":true}', "null", '{"answer":'],
    ids=["empty-blocks", "json-object", "json-null", "malformed-json"],
)
async def test_pi_sdk_preserves_confirmed_terminal_text(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, text: str
) -> None:
    response = terminal_text_stream(text)
    if not text:
        response = leading_block(response, {"type": "text", "text": ""})
    async with (
        model_peer(responses=(response,)) as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        registration = gate.owner.registration
        await gate.key(kora_capture)

        answer = await gate.prompt(PROMPT)
        result = await gate.release(natural=True)

        assert (answer, result) == (text, 0)
        assert registration is not None
        assert gate.owner.registration == registration
        assert len(peer.requests) == 1
        gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted", [False, True], ids=["no-text", "missing-eof"])
async def test_pi_sdk_refuses_unconfirmed_empty_terminal(
    installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    interrupted: bool,
) -> None:
    response = terminal_text_stream("")
    if not interrupted:
        start, _, _, _, *ending = response.split(b"\n\n")
        response = leading_block(
            b"\n\n".join((start, *ending)),
            {"type": "thinking", "thinking": "considered", "signature": "fixture"},
        )
    async with (
        model_peer(responses=(response,), interrupted=interrupted) as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        registration = gate.owner.registration
        await gate.key(kora_capture)

        await assert_unadmitted_terminal_refused(gate)
        result = await gate.release(natural=True)

        assert result == 1
        assert registration is not None
        assert gate.owner.registration == registration
        assert len(peer.requests) == 1
        gate.assert_reaped()


@pytest.mark.asyncio
async def test_pi_gated_stdio_observes_eof_with_unconsumed_input() -> None:
    endpoint, peer = socket.socketpair()
    clock = SystemClock()
    content = b"buffered-input"
    with endpoint, peer:
        peer.setblocking(False)
        owner = GatedStdio(endpoint, MAX_FRAME_BYTES - 1)
        await owner.prepare(clock.monotonic_ns() + SECOND, clock)
        reader, _ = owner.borrow()
        assert isinstance(reader, StdioReader)
        try:
            await asyncio.get_running_loop().sock_sendall(peer, content)
            peer.shutdown(socket.SHUT_WR)
            await until(lambda: reader.input_closed)

            assert reader.received == len(content)
            assert not reader.at_eof()
            assert await reader.readexactly(len(content)) == content
            assert reader.at_eof()
        finally:
            await owner.settle(clock.monotonic_ns() + SECOND, clock)
    assert owner.closed


@pytest.mark.parametrize("outside_result", [True, False], ids=["envelope", "result"])
def test_pi_mcp_witness_refuses_extra_response_fields(outside_result: bool) -> None:
    result: JsonObject = {
        "content": [{"type": "text", "text": RESULT}],
        "isError": False,
    }
    frame: JsonObject = {"jsonrpc": "2.0", "id": 2, "result": result}
    parsed = parse_mcp_response(canonical_bytes(frame) + b"\n", 2, "tools/call")
    assert (
        parsed.message.model_dump(mode="json", by_alias=True, exclude_unset=True)
        == frame
    )
    target = frame if outside_result else result
    target["fixtureNote"] = "unexpected field"
    with pytest.raises(McpWitnessRefused, match=r"^pi_mcp_witness_refused$"):
        parse_mcp_response(canonical_bytes(frame) + b"\n", 2, "tools/call")


class StagedIntentOwner(ParentLifetime):
    def cleanup_waits_for_registration(self) -> bool:
        return self._cleanup_pending(self.invocation_cleanup.selected)

    async def receive_role(
        self, parent: ResourceId, original: ProcessRegistration, channel: BoundedChannel
    ) -> None:
        await self._register_pi_role(
            self.records[parent],
            original,
            channel,
            "sdk",
            await channel.read_frame(self.deadline(), 256),
            self.deadline(),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("registration", ["lost", "previous", "stopped"])
async def test_staged_pi_intent_needs_current_registration_and_live_admission(
    tmp_path: Path, registration: str, kora_capture: Capture
) -> None:
    clock = ControlledLifetimeClock()
    owner = StagedIntentOwner(
        clock=clock, limits=limits(), launcher=installed_launcher(tmp_path)
    )
    runtime: LocalRuntime | None = None
    sockets = TemporaryDirectory(prefix="kora-pi-gate-", dir="/tmp")
    try:
        tree = await owner.reserve(
            ReservationRequest(
                operation_id=new_operation_id(), kind=ResourceKind.TEMPORARY_TREE
            )
        )
        acquired = await owner.acquire(
            tree.token, new_operation_id(), TemporaryTreeRequest()
        )
        await owner.acknowledge(tree.token, acquired.operation_id, acquired.revision)
        original_root = acquired.registration
        assert isinstance(original_root, TemporaryTreeRegistration)
        path, _ = retained_journal(tmp_path, owner.invocation_id)
        root = path.parent / tree.token.resource_id
        (root / "checkout").mkdir(mode=0o700)
        context = replace(
            context_for(kora_capture), attempt_id=None, request_digest=None
        )
        runtime = await LocalRuntime.open(
            LocalRuntimeConfiguration(state_root=str(root)),
            context,
            socket_directory=Path(sockets.name).resolve() / "s",
            conformance=(owner, original_root),
        )
        here = NativeIdentityReader().read(os.getpid()).process
        assert here is not None
        workload = pi_read_workload(root, runtime.execution_domain_id, here.identity)
        async with asyncio.timeout(15):
            await runtime.submit(
                workload.model_copy(
                    update={
                        "kind": "command",
                        "resolved_config": JsonObjectField(
                            {
                                "cmd": [sys.executable, "-I", "-c", "pass"],
                                "workspace": {"repo": "local"},
                            }
                        ),
                    }
                ),
                context,
            )
        runtime_record = next(
            record
            for record in owner.records.values()
            if record.entry.kind is ResourceKind.LOCAL_RUNTIME_DOMAIN
        )
        original_runtime = runtime_record.entry.registration
        assert isinstance(original_runtime, LocalRuntimeRegistration)
        original = original_runtime.runner
        if registration != "lost":
            original = ProcessRegistration(
                process=here.identity,
                acquisition_operation_id=new_operation_id(),
                process_group_id=here.process_group_id,
                session_id=here.session_id,
            )
        intent = PiReadIntent(role="sdk", operation=new_operation_id())
        outside, inside = socket.socketpair()
        with outside, inside:
            controller = BoundedChannel(outside, clock)
            supervisor = BoundedChannel(inside, clock)
            receiving = asyncio.create_task(
                owner.receive_role(
                    runtime_record.entry.resource_id, original, controller
                )
            )
            try:
                await supervisor.write_frame(
                    intent.model_dump_json().encode(), owner.deadline()
                )
                assert await supervisor.read_frame(
                    owner.deadline(), 256
                ) == intent.acknowledgement("intent")
                path, snapshot = retained_journal(tmp_path, owner.invocation_id)
                pending = next(
                    entry
                    for entry in snapshot.entries
                    if entry.acquisition_id == intent.operation
                )
                assert pending.parent_resource_id == runtime_record.entry.resource_id
                assert pending.state is ResourceState.ACQUIRING
                assert pending.registration is None
                if registration != "lost":
                    working = owner.records[tree.token.resource_id].directory
                    assert working is not None
                    gate = start_gated(
                        ProcessLaunch(
                            executable=sys.executable,
                            argv=(sys.executable, "-I", "-c", "raise SystemExit(88)"),
                            environment=(),
                            working_directory_resource_id=tree.token.resource_id,
                            stdin=None,
                            stdout=None,
                            stderr=None,
                            domain=ProcessDomain.DETACHED,
                        ),
                        intent.operation,
                        working.descriptor,
                        owner.deadline(),
                        clock,
                        NativeIdentityReader(clock=clock),
                        wait_owner=AdoptedReaper(),
                    )
                    try:
                        current = await gate.prepare()
                        if registration == "stopped":
                            owner.request_close(None)
                            reported = current
                            reason = LifetimeReason.EFFECT_UNSETTLED
                        else:
                            previous = original_runtime.runner.acquisition_operation_id
                            reported = current.model_copy(
                                update={"acquisition_operation_id": previous}
                            )
                            reason = LifetimeReason.IDENTITY_MISMATCH
                        await supervisor.write_frame(
                            reported.model_dump_json().encode(), owner.deadline()
                        )
                        with pytest.raises(LifetimeError) as refused:
                            await receiving
                        assert refused.value.reason is reason
                    finally:
                        status = await gate.release_unactivated(owner.deadline())
                        assert status != 88
                    if registration == "stopped":
                        assert (
                            owner.records[pending.resource_id].entry.registration
                            == current
                        )
                        return
                else:
                    supervisor.close()
                    with pytest.raises(ChannelError) as refused:
                        await receiving
                    assert refused.value.reason is ChannelFailure.CLOSED
                assert owner.records[pending.resource_id].entry.registration is None
            finally:
                if not receiving.done():
                    receiving.cancel()
                    await asyncio.gather(receiving, return_exceptions=True)
        closed = owner.request_close(None)
        assert runtime_record.supervision is not None
        await asyncio.wait_for(runtime_record.supervision, 5)
        assert runtime_record.supervisor is not None
        assert runtime_record.supervisor.confirmed
        assert owner.cleanup_waits_for_registration()
        assert not closed.done()
        await dispose_test_owner(owner, clock)
        assert closed.result().state is CleanupOutcome.UNKNOWN
        assert path.is_file()
        retained = root.stat()
        assert (retained.st_dev, retained.st_ino, retained.st_uid) == (
            original_root.device,
            original_root.inode,
            original_root.owner_uid,
        )
    finally:
        try:
            if runtime is not None:
                await runtime.close()
            await dispose_test_owner(owner, clock)
        finally:
            sockets.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "success",
        "mismatch",
        "limit",
        "foreign",
        "closed",
        "replay",
        "bash-denied",
        "http-401",
        "http-429",
        "http-500",
        "missing",
        "candidate",
        "harness_home",
        "shell-closed",
        "error",
        "timeout",
        "invalid",
    ],
)
async def test_pi_ordinary_installed_supervisor_uses_qualified_kit(
    materialized_stage: PiInstallation, tmp_path: Path, kora_capture: Capture, case: str
) -> None:
    await installed_session(materialized_stage, tmp_path, kora_capture, case)


@pytest.mark.parametrize("case", ["success", "platform", "pin"])
def test_ordinary_installed_doctor_verifies_pi_without_a_key(
    materialized_stage: PiInstallation, tmp_path: Path, sqlite_template: Path, case: str
) -> None:
    doctor(materialized_stage, tmp_path, sqlite_template, case)


@pytest.mark.asyncio
async def test_ordinary_installed_production_pi_rejects_wrong_pin_before_key(
    materialized_stage: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    await production_refusal(materialized_stage, tmp_path, kora_capture)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["queued", "entered", "admitted", "moved"])
async def test_ordinary_installed_pi_stop_owns_original_key_read(
    materialized_stage: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    case: str,
) -> None:
    await stop_during_read(materialized_stage, tmp_path, kora_capture, case)


@pytest.mark.parametrize(
    "member",
    [
        "node",
        "bridge/node_modules/@earendil-works/pi-ai/package.json",
        "bridge/node_modules/@earendil-works/pi-coding-agent/package.json",
        "bridge/dist/standard_entry.js",
    ],
)
def test_ordinary_installed_doctor_refuses_substituted_members(
    copied_stage: Path, tmp_path: Path, sqlite_template: Path, member: str
) -> None:
    path = copied_stage / "installed" / member
    path.chmod(0o700)
    path.write_bytes(b"substitution")
    receipt = copied_stage / "manifest.json"
    original = receipt.read_bytes()
    receipt.unlink()
    pin = write_manifest(copied_stage)
    receipt.chmod(0o600)
    clock = SystemClock()
    kit = verify_pi_installation(
        copied_stage,
        clock.monotonic_ns() + 15 * SECOND,
        clock,
        expected_digest=pin,
        stable_placement=True,
    )
    if member == "bridge/dist/standard_entry.js":
        receipt.write_bytes(original)

    doctor(kit, tmp_path, sqlite_template, "substituted")


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", [False, True])
async def test_ordinary_installed_pi_retries_only_unresolved_closure(
    materialized_stage: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    blocked: bool,
) -> None:
    await retry_closure(materialized_stage, tmp_path, kora_capture, blocked)
