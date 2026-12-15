import asyncio
import fcntl
import hashlib
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Final, Protocol, cast

import pytest

from kora.conformance.capture import Capture
from kora.conformance.common import (
    context_for,
)
from kora.ir.globs import Fuel
from kora.ir.json import JsonObject, JsonValue
from kora.ir.vcs_ref_json import canonical_bytes, decode_strict_json
from kora.plugins.harness.pi.bridge_protocol import (
    MAX_FRAME_BYTES,
    MAX_HISTORY_BYTES,
    MAX_PROMPT_BYTES,
    MAX_USAGE_BYTES,
    BridgeChannel,
    BridgeRefused,
    FileHistory,
)
from kora.plugins.harness.pi.file_call import FileOperation, PiFileCalls
from kora.plugins.harness.pi.installation import (
    InstallationRefused,
    PiInstallation,
    verify_mcp_witness_installation,
    verify_pi_installation,
)
from kora.plugins.harness.pi.mcp_witness_call import (
    MCP_WITNESS_TOOL,
    POLICY_DENIED,
    McpWitnessRefused,
    PiMcpWitnessCall,
)
from kora.plugins.harness.pi.shell_call import (
    BashRequest,
)
from kora.plugins.policy.allow_deny import AllowDenyPolicy, McpWitnessPolicy
from kora.plugins.policy.allow_deny.arguments import (
    ArgumentInvalid,
    checked_absence,
    same_link,
)
from kora.plugins.runtime.local.command_stop import (
    ScopedAmbiguitySource,
    ScopedStopAmbiguity,
)
from kora.plugins.runtime.local.scoped_shell import (
    OUTPUT_BYTES,
    ScopedShellStopObservation,
)
from kora.protocols.common import (
    FileStopBinding,
    PolicyFileEvidence,
    PolicyPathEvidence,
    ProtocolContext,
)
from kora.protocols.errors import KoraProtocolError
from kora.protocols.lifetime import (
    new_operation_id,
)
from kora.protocols.policy import (
    PolicyClient,
    PolicyDecision,
    PolicyFileRefused,
    PolicyFileTool,
    PolicyLayers,
    ToolCallRequest,
)
from kora.protocols.time import Clock, SystemClock
from kora.runner.agent import BoundPolicy
from kora.runner.calls import CallScope
from kora.runner.identity import CensusAmbiguity, CensusCondition
from kora.runner.native_io import observed
from kora.runner.process_stdio import StdioReader
from tests.plugins.harness.claude.scripted_model import end_stream, tool_stream
from tests.plugins.policy.policy_support import layers, policy, workspace
from tests.plugins.runtime.local.frames_support import StepClock
from tests.plugins.runtime.local.mcp_witness_peer import (
    DESCRIPTION,
    MALFORMED,
    MODE,
    RESULT,
    STDERR,
)
from tests.plugins.runtime.local.pi_mcp_witness import (
    McpLaunchBarrier,
    McpWitnessPeer,
    parse_mcp_response,
)
from tests.plugins.runtime.local.pi_native_support import (
    AMBIENT,
    FIXTURE_KEY,
    MODEL,
    MODEL_BYTES,
    NONCE,
    PROCESS_CLEANUP_NS,
    PROMPT,
    SECOND,
    FixtureFiles,
    ObservedBashPolicy,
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
    tool_result,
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
    VerifyBarrier,
    WitnessRead,
)
from tests.plugins.runtime.local.test_scoped_file_mutation import HOLD_REVALIDATION
from tests.plugins.runtime.local.test_scoped_shell import (
    DESCENDANT,
    assert_gone,
    current_identity,
    gate_descriptors,
    python_command,
    subreaper,
)
from tests.support.local_peers import until

BASH_CALL_ID: Final[str] = "toolu_scripted_0"


def pad_with_comments(response: bytes, size: int) -> bytes:
    padding = size - len(response)
    assert padding >= 4
    full, tail = divmod(padding, 3000)
    if tail < 4:
        full -= 1
        tail += 3000
    return (
        (b": " + b"x" * 2996 + b"\n\n") * full
        + b": "
        + b"x" * (tail - 4)
        + b"\n\n"
        + response
    )


@pytest.mark.asyncio
async def test_pi_bash_executes_exact_approved_call_once(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    command = (
        "printf 'one\\n' >> executions; "
        "printf 'shell-output-marker'; "
        "printf 'shell-stderr-marker' >&2; exit 7"
    )
    response = pad_with_comments(requested_bash(command), MODEL_BYTES // 2)
    terminal = pad_with_comments(
        usage_stream(end_stream(MODEL), b"{}", b"{}").replace(
            b'"done"', b'"provider-event-marker"'
        ),
        MODEL_BYTES // 2,
    )
    assert len(response) + len(terminal) == MODEL_BYTES
    async with (
        model_peer(responses=(response, terminal)) as peer,
        bash_witness(installation, tmp_path, kora_capture) as witness_,
    ):
        gate = witness_.gate
        continue_response = asyncio.Event()
        peer.continuation_gate = continue_response
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        registration = gate.owner.registration

        async with asyncio.TaskGroup() as tasks:
            pending = tasks.create_task(gate.prompt(PROMPT))
            try:
                async with asyncio.timeout(5):
                    await peer.continuing.wait()
                gate.require_binding()
                assert registration is not None
                assert gate.owner.registration == registration
                (first_row,), first_usage = gate.usage()
                assert not first_usage.observation_gap
            finally:
                continue_response.set()
        text = pending.result()
        exit_code = await gate.release(natural=True)

        assert (text, exit_code) == ("provider-event-marker", 0)
        (row,), usage = gate.usage()
        assert row.output_tokens == 24
        assert row == first_row
        assert usage.completeness == "partial"
        assert usage.observation_gap
        assert usage.observed_at == first_usage.observed_at
        assert usage.observation_sequence != first_usage.observation_sequence
        gate.assert_reaped()
        assert not witness_.scoped.occupied
        assert (gate.checkout.path / "executions").read_text() == "one\n"
        assert witness_.policy.requests == [
            ToolCallRequest(
                harness="pi",
                tool="Bash",
                tool_use_id=BASH_CALL_ID,
                agent_id=None,
                arguments={"command": command},
                workspace=workspace(gate.checkout.path),
                node_path="graph.node",
            )
        ]
        assert witness_.policy.decisions == [PolicyDecision(True, "allowed")]
        initial, continuation = peer.requests
        assert initial.authorized
        assert continuation.authorized
        assert initial.document["model"] == continuation.document["model"] == MODEL
        assert initial.document["tools"] == continuation.document["tools"]
        advertised = initial.document["tools"]
        assert isinstance(advertised, list)
        assert len(advertised) == 1
        tool = advertised[0]
        assert isinstance(tool, dict)
        assert tool["name"] == "bash"
        assert tool["input_schema"] == {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
            "additionalProperties": False,
        }
        expected = '{"exit_code":7,"stdout":"shell-output-marker"}'
        assert witness_.results == [expected]
        assert witness_.dispatches == 1
        assert continuation.document["messages"] == [
            {"role": "user", "content": [{"type": "text", "text": PROMPT}]},
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": BASH_CALL_ID,
                        "name": "bash",
                        "input": {"command": command},
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": BASH_CALL_ID,
                        "content": expected,
                        "is_error": False,
                    }
                ],
            },
        ]
        diagnostics = repr(kora_capture.finish())
        for forbidden in (
            FIXTURE_KEY,
            command,
            "shell-output-marker",
            "shell-stderr-marker",
            "provider-event-marker",
        ):
            assert forbidden not in diagnostics


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["namespace", "file-rule", "protected-path"])
async def test_pi_bash_namespace_deny_prevents_launch(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, reason: str
) -> None:
    command = "touch effect" if reason == "namespace" else "touch apply_patch"
    namespace = ("Bash(touch *)",) if reason == "namespace" else ("Edit(effect)",)
    chosen = layers(
        namespace=policy(deny=() if reason == "protected-path" else namespace),
        node=policy(allow=("Bash(touch *)",)),
    )
    protected = ("effect",) if reason == "protected-path" else ()
    async with (
        model_peer(responses=(requested_bash(command),)) as peer,
        bash_witness(
            installation, tmp_path, kora_capture, chosen, protected=protected
        ) as witness_,
    ):
        gate = witness_.gate
        files = FixtureFiles(gate.checkout.path)
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        with pytest.raises(BridgeRefused):
            await gate.prompt(PROMPT)
        await gate.release(natural=False)

        assert len(peer.requests) == 1
        assert len(witness_.policy.requests) == 1
        assert witness_.policy.decisions == [
            PolicyDecision(
                False,
                "namespace.deny.0" if reason == "namespace" else "argument_invalid",
            )
        ]
        assert witness_.results == []
        assert witness_.dispatches == 0
        assert not witness_.scoped.occupied
        files.assert_unchanged()
        gate.assert_reaped()


def invalid_bash_response(reason: str, command: str) -> bytes:
    documented = requested_bash(command)
    parts = documented.split(b"\n\n")[:-1]
    start, block, delta, close, stopped, terminal = parts
    match reason:
        case "duplicate-argument":
            parts[2] = delta.replace(
                b'\\"command\\"', b'\\"command\\":\\"touch effect\\",\\"command\\"'
            )
        case "repaired-argument":
            parts[2] = delta.replace(b'}"}', b'"}', 1)
        case "extra-argument":
            parts[2] = delta.replace(b'{\\"command', b'{\\"extra\\":true,\\"command')
        case "duplicate-event-field":
            parts[2] = delta.replace(b'"index":0', b'"index":0,"index":0')
        case "wrong-model":
            parts[0] = start.replace(MODEL.encode(), b"unexpected-model")
        case "duplicate-call":
            parts = [
                start,
                block,
                delta,
                close,
                *(
                    part.replace(b'"index":0', b'"index":1')
                    for part in (block, delta, close)
                ),
                stopped,
                terminal,
            ]
        case "dangling-call":
            parts.remove(close)
        case "unknown-index":
            parts[2] = delta.replace(b'"index":0', b'"index":1')
        case "input-seed":
            parts[1] = block.replace(
                b'"input":{}', b'"input":{"command":"touch effect"}'
            )
        case "wrong-tool":
            parts[1] = block.replace(b'"name":"bash"', b'"name":"other"')
        case "noncanonical-id":
            parts[1] = block.replace(BASH_CALL_ID.encode(), b"call.with.dot")
        case "wrong-stop":
            parts[4] = stopped.replace(b'"tool_use"', b'"end_turn"')
        case "incomplete-frame":
            return documented[:-1]
        case "invalid-utf8":
            return documented + b":\xff\n\n"
        case "partial-then-more":
            return documented + block
        case "credential-command":
            return requested_bash(f"touch effect; printf {FIXTURE_KEY}")
        case _:
            raise AssertionError(reason)
    changed = b"\n\n".join(parts) + b"\n\n"
    assert changed != documented
    return changed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "duplicate-argument",
        "repaired-argument",
        "extra-argument",
        "duplicate-event-field",
        "wrong-model",
        "duplicate-call",
        "dangling-call",
        "unknown-index",
        "input-seed",
        "wrong-tool",
        "noncanonical-id",
        "wrong-stop",
        "incomplete-frame",
        "invalid-utf8",
        "partial-then-more",
        "credential-command",
    ],
)
async def test_pi_bash_refuses_unbound_or_abandoned_call(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, reason: str
) -> None:
    response = invalid_bash_response(reason, "touch effect")
    async with (
        model_peer(responses=(response,)) as peer,
        bash_witness(installation, tmp_path, kora_capture) as witness_,
    ):
        gate = witness_.gate
        effect = gate.checkout.path / "effect"
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        with pytest.raises(BridgeRefused):
            await gate.prompt(PROMPT)
        await gate.release(natural=False)

        assert len(peer.requests) == 1
        assert peer.connections == 1
        assert witness_.policy.requests == witness_.results == []
        assert witness_.dispatches == 0
        assert not witness_.scoped.occupied
        assert not effect.exists()
        gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize("revocation", ["cancellation", "lost-peer", "stale-allow"])
async def test_pi_bash_abandons_pending_policy_before_dispatch(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, revocation: str
) -> None:
    policy_release = asyncio.Event()
    response = requested_bash("touch effect")
    async with (
        model_peer(responses=(response,)) as peer,
        bash_witness(
            installation, tmp_path, kora_capture, policy_release=policy_release
        ) as witness_,
    ):
        gate = witness_.gate
        effect = gate.checkout.path / "effect"
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        pending = asyncio.create_task(gate.prompt(PROMPT))
        try:
            async with asyncio.timeout(5):
                await witness_.policy.entered.wait()

            if revocation == "cancellation":
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
            else:
                if revocation == "lost-peer":
                    gate.owner.signal(signal.SIGKILL, gate.cutoff_ns)
                else:
                    gate.stop()
                    policy_release.set()
                with pytest.raises(BridgeRefused):
                    await pending
        finally:
            policy_release.set()
            if not pending.done():
                pending.cancel()
                await observed(pending)
        await gate.release(natural=False)

        assert len(peer.requests) == 1
        assert len(witness_.policy.requests) == 1
        if revocation == "stale-allow":
            assert witness_.policy.decisions == [PolicyDecision(True, "allowed")]
        else:
            assert witness_.policy.cancelled.is_set()
        assert witness_.results == []
        assert witness_.dispatches == 0
        assert not witness_.scoped.occupied
        assert not effect.exists()
        gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "cumulative-overflow",
        "missing-start",
        "missing-delimiter",
        "another-call",
        "non-string-text-seed",
        "wrong-model",
    ],
)
async def test_pi_bash_requires_complete_continued_response(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, reason: str
) -> None:
    first = requested_bash("printf one >> effects")
    second = end_stream(MODEL)
    if reason == "cumulative-overflow":
        padding = (b": " + b"x" * 2996 + b"\n\n") * 44
        first, second = padding + first, padding + second
        assert max(len(first), len(second)) < MODEL_BYTES < len(first) + len(second)
    elif reason == "missing-start":
        _, second = second.split(b"\n\n", 1)
    elif reason == "missing-delimiter":
        second = second[:-1]
    elif reason == "another-call":
        second = first
    elif reason == "non-string-text-seed":
        second = second.replace(b'"type":"text","text":""', b'"type":"text","text":123')
        assert second != end_stream(MODEL)
    else:
        second = end_stream("unexpected-model")
    async with (
        model_peer(responses=(first, second)) as peer,
        bash_witness(installation, tmp_path, kora_capture) as witness_,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        with pytest.raises(BridgeRefused):
            await gate.prompt(PROMPT)
        await gate.release(natural=False)

        assert len(peer.requests) == 2
        assert len(witness_.policy.requests) == len(witness_.results) == 1
        assert (gate.checkout.path / "effects").read_text() == "one"
        assert not witness_.scoped.occupied
        gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize("location", ["initial", "text", "thinking"])
async def test_pi_bash_rejects_credential_in_model_request_body(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, location: str
) -> None:
    key = MODEL if location == "initial" else 'private-echo-"quoted"-credential'
    first = requested_bash("printf one >> effects")
    if location == "text":
        first = leading_block(first, {"type": "text", "text": key})
    elif location == "thinking":
        first = leading_block(
            first,
            {"type": "thinking", "thinking": key, "signature": "fixture-signature"},
        )
    async with (
        model_peer(responses=(first,), key=key) as peer,
        bash_witness(installation, tmp_path, kora_capture) as witness_,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)
        await gate.key(kora_capture, key)

        with pytest.raises(BridgeRefused):
            await gate.prompt(PROMPT)
        await gate.release(natural=False)

        expected = int(location != "initial")
        assert peer.connections == peer.header_count == len(peer.requests) == expected
        assert len(witness_.policy.requests) == len(witness_.results) == expected
        assert (gate.checkout.path / "effects").exists() == bool(expected)
        assert not witness_.scoped.occupied
        if location != "initial":
            assert key not in repr(kora_capture.finish())
        gate.assert_reaped()


@pytest.mark.asyncio
async def test_pi_bash_refuses_oversized_outbound_body_before_transfer(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    prompt = "p" * 32_768
    echo = "t" * (240 * 1024)
    first = leading_block(
        requested_bash("printf one >> effects"), {"type": "text", "text": echo}
    )
    assert len(first) < MODEL_BYTES < len(echo) + len(prompt)
    async with (
        model_peer(responses=(first,)) as peer,
        bash_witness(installation, tmp_path, kora_capture) as witness_,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        with pytest.raises(BridgeRefused):
            await gate.prompt(prompt)
        await gate.release(natural=False)

        assert peer.connections == peer.header_count == len(peer.requests) == 1
        assert len(witness_.policy.requests) == len(witness_.results) == 1
        assert (gate.checkout.path / "effects").read_text() == "one"
        assert not witness_.scoped.occupied
        gate.assert_reaped()


def shell_stop_observation(
    observation: ScopedShellStopObservation | None, *, lose_sdk: bool
) -> str:
    report: JsonObject = {"original_call_retained": observation is not None}
    if observation is not None:
        report["wait_observed"] = observation.wait_observed
        report["gate_released"] = observation.gate_released
        report["capture_eofs"] = (
            None if observation.capture_eofs is None else list(observation.capture_eofs)
        )
        ambiguity = observation.first_ambiguity
        report["first_ambiguity"] = None
        if ambiguity is not None:
            conditions: list[JsonValue] | None = (
                None
                if ambiguity.census_conditions is None
                else [
                    condition.value for condition in sorted(ambiguity.census_conditions)
                ]
            )
            details: JsonObject = {
                "source": ambiguity.source.value,
                "census_complete": ambiguity.census_complete,
                "census_conditions": conditions,
            }
            if not lose_sdk and ambiguity.census_branch is not None:
                details["census_branch"] = ambiguity.census_branch.value
            report["first_ambiguity"] = details
    return json.dumps(report, separators=(",", ":"))


def test_shell_stop_records_census_branch_only_for_explicit_stop() -> None:
    ambiguity = ScopedStopAmbiguity(
        ScopedAmbiguitySource.CENSUS,
        False,
        frozenset({CensusCondition.CUTOFF}),
        CensusAmbiguity.OVERLAP,
    )
    observation = ScopedShellStopObservation(True, None, (True, False), ambiguity)
    original = (
        '{"original_call_retained":true,"wait_observed":true,"gate_released":null,'
        '"capture_eofs":[true,false],"first_ambiguity":{"source":"census",'
        '"census_complete":false,"census_conditions":["saw_census_cutoff"]'
    )

    explicit = shell_stop_observation(observation, lose_sdk=False)
    lost = shell_stop_observation(observation, lose_sdk=True)
    released = shell_stop_observation(None, lose_sdk=False)

    assert explicit == original + ',"census_branch":"overlap"}}'
    assert lost == original + "}}"
    assert released == '{"original_call_retained":false}'


class _TestItemRequest(Protocol):
    @property
    def node(self) -> pytest.Item: ...


async def assert_stopped_shell(
    installation: PiInstallation,
    path: Path,
    capture: Capture,
    request: _TestItemRequest,
    *,
    lose_sdk: bool,
) -> None:
    script = DESCENDANT.replace(
        "record('ready', 1)", "record('effect', 1)\nrecord('ready', 1)"
    )
    async with (
        model_peer(responses=(requested_bash(python_command(script)),)) as peer,
        bash_witness(installation, path, capture) as witness_,
    ):
        gate = witness_.gate
        workspace_ = gate.checkout.path
        await gate.start(peer.origin)
        await gate.key(capture)
        registration = gate.owner.registration
        pending = asyncio.create_task(gate.prompt(PROMPT))
        try:
            await until(
                lambda: (
                    pending.done()
                    or (
                        (workspace_ / "ready").exists()
                        and (workspace_ / "descendant").exists()
                    )
                )
            )
            assert not pending.done()
            assert witness_.scoped.occupied
            assert (workspace_ / "effect").read_text() == "1"
            descendant = current_identity(workspace_ / "descendant")
            leader = current_identity(workspace_ / "leader")
            native = gate.identities.read(descendant.pid).process
            assert native is not None
            assert native.process_group_id != leader.pid

            if lose_sdk:
                gate.owner.signal(signal.SIGKILL, gate.cutoff_ns)
                assert not gate.stopped
            else:
                gate.stop()
            with pytest.raises(BridgeRefused) as refused:
                await pending
            assert refused.value.code == "closed"
            try:
                await witness_.require_shell_settled(capture)
            finally:
                if sys.platform == "darwin":
                    request.node.user_properties.append(
                        (
                            "pi_original_shell_stop",
                            shell_stop_observation(
                                witness_.scoped.retained_stop_observation(),
                                lose_sdk=lose_sdk,
                            ),
                        )
                    )
            exit_status = await gate.release(natural=False)
        finally:
            if not pending.done():
                pending.cancel()
                await observed(pending)

        if lose_sdk:
            assert exit_status == -signal.SIGKILL
        else:
            assert exit_status in (1, -signal.SIGTERM, -signal.SIGKILL)
        assert gate.owner.registration == registration
        assert_gone(leader)
        assert_gone(descendant)
        assert not witness_.scoped.occupied
        assert len(witness_.policy.requests) == 1
        assert witness_.dispatches == 1
        assert witness_.results == []
        assert len(peer.requests) == 1
        assert (workspace_ / "effect").read_text() == "1"
        assert not (workspace_ / "executions").exists()
        gate.assert_reaped()


@pytest.mark.asyncio
async def test_pi_bash_stop_reaps_descendant_and_closes_io(
    installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    request: _TestItemRequest,
) -> None:
    await assert_stopped_shell(
        installation, tmp_path, kora_capture, request, lose_sdk=False
    )


@pytest.mark.asyncio
async def test_pi_bash_lost_result_retains_original_owner(
    installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    request: _TestItemRequest,
) -> None:
    await assert_stopped_shell(
        installation, tmp_path, kora_capture, request, lose_sdk=True
    )


BASH_IO_PROBE: Final[str] = """
import os
import stat
import sys
from pathlib import Path
assert os.read(0, 1) == b''
assert stat.S_ISCHR(os.fstat(0).st_mode)
assert stat.S_ISFIFO(os.fstat(1).st_mode)
assert stat.S_ISFIFO(os.fstat(2).st_mode)
assert os.fstat(1).st_ino != os.fstat(2).st_ino
try:
    os.fstat(int(sys.argv[1]))
except OSError:
    pass
else:
    raise RuntimeError('unexpected inherited descriptor')
assert not any('ANTHROPIC' in key or 'PI_' in key for key in os.environ)
fixture_key = 'pi-sdk-scripted-' + 'credential-9f71'
assert not any(fixture_key in value for value in os.environ.values())
assert Path(os.environ['HOME']).name == 'shell-home'
assert Path(os.environ['TMPDIR']).name == 'shell-temp'
assert os.environ['PWD'] == os.getcwd()
assert os.environ['PATH'] == '/usr/bin:/bin'
assert len(os.environ['KORA_SCOPED_SHELL']) == 32
print('fixture-stderr-marker', file=sys.stderr)
os.write(1, Path('output').read_bytes())
"""


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["settled", "raw-overflow", "encoded-overflow"])
async def test_pi_bash_preserves_scoped_shell_io_bounds(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, outcome: str
) -> None:
    async with (
        model_peer() as peer,
        bash_witness(installation, tmp_path, kora_capture) as witness_,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        assert gate.channel is not None
        info = cast(socket.socket, gate.streams[1].get_extra_info("socket"))
        descriptor = fcntl.fcntl(info.fileno(), fcntl.F_DUPFD, 129)
        private_text = "independent-output-mask"
        kora_capture.scope.admit(private_text)
        output = {
            "settled": private_text.encode() + b"\xff",
            "raw-overflow": b"x" * (OUTPUT_BYTES + 1),
            "encoded-overflow": b'"' * (OUTPUT_BYTES // 2),
        }[outcome]
        (gate.checkout.path / "output").write_bytes(output)
        peer.responses = (
            requested_bash(python_command(BASH_IO_PROBE, str(descriptor))),
            end_stream(MODEL),
        )
        try:
            if outcome == "settled":
                assert await gate.prompt(PROMPT) == "done"
            else:
                with pytest.raises(BridgeRefused):
                    await gate.prompt(PROMPT)
        finally:
            os.close(descriptor)
        await gate.release(natural=outcome == "settled")

        if outcome == "settled":
            assert witness_.results == ['{"exit_code":0,"stdout":"[redacted]�"}']
            assert len(peer.requests) == 2
        else:
            assert witness_.results == []
            assert len(peer.requests) == 1
        assert len(witness_.policy.requests) == 1
        assert not witness_.scoped.occupied
        assert private_text not in repr(kora_capture.finish())
        gate.assert_reaped()


def bash_call_frame(challenge: str, /, **overrides: str) -> bytes:
    return (
        json.dumps(
            {
                "kind": "bash_call",
                "nonce": NONCE,
                "challenge": challenge,
                "id": BASH_CALL_ID,
                "call": "c" * 32,
                "command": "printf one >> effects",
            }
            | overrides,
            separators=(",", ":"),
        ).encode()
        + b"\n"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wrong_field", ["nonce", "challenge", "call", "id", "terminal"]
)
async def test_pi_bash_refuses_wrong_control_binding(
    installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    wrong_field: str,
) -> None:
    async with (
        bash_witness(installation, tmp_path, kora_capture) as witness_,
        model_peer() as peer,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)
        async with prepared_channel(kora_capture, StepClock(), shell=gate.shell) as (
            channel,
            reader,
            streams,
            _,
        ):
            pending = asyncio.create_task(channel.prompt(PROMPT))
            async with asyncio.timeout(5):
                challenge = await control_challenge(streams[0], "prompt")

            if wrong_field == "terminal":
                frame = bridge_reply("terminal", challenge)
            else:
                value = {
                    "nonce": "a" * 32,
                    "challenge": "b" * 32,
                    "call": challenge,
                    "id": "a.b",
                }[wrong_field]
                frame = bash_call_frame(challenge, **{wrong_field: value})
            reader.feed_data(frame)
            with pytest.raises(BridgeRefused) as refused:
                await pending

        assert refused.value.code == "protocol"
        assert witness_.policy.requests == witness_.results == []
        assert witness_.dispatches == 0
        assert not (gate.checkout.path / "effects").exists()


class WriteObservationClock(SystemClock):
    def __init__(self) -> None:
        self.waiting = asyncio.Event()

    async def sleep_until(self, deadline_ns: int) -> None:
        self.waiting.set()
        await super().sleep_until(deadline_ns)


@pytest.mark.asyncio
@pytest.mark.parametrize("revocation", ["duplicate", "stop"])
async def test_pi_bash_revokes_blocked_result_without_replay(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, revocation: str
) -> None:
    clock = WriteObservationClock()
    async with (
        bash_witness(installation, tmp_path, kora_capture) as witness_,
        model_peer() as peer,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)
        async with prepared_channel(kora_capture, clock, shell=gate.shell) as (
            channel,
            reader,
            streams,
            _,
        ):
            peer_reader, peer_writer = streams
            transport = peer_writer.transport
            assert isinstance(transport, asyncio.Transport)
            pending = asyncio.create_task(channel.prompt(PROMPT))
            async with asyncio.timeout(5):
                challenge = await control_challenge(peer_reader, "prompt")
                transport.pause_reading()
                command = python_command(
                    "from pathlib import Path; Path('effects').write_text('one'); "
                    "print('x' * 6000)"
                )
                frame = bash_call_frame(challenge, command=command)
                reader.feed_data(frame)
                await clock.waiting.wait()

                if revocation == "duplicate":
                    reader.feed_data(frame)
                else:
                    channel.revoke()
                with pytest.raises(BridgeRefused) as refused:
                    await pending
                transport.resume_reading()
                partial = await peer_reader.read()

        assert refused.value.code == (
            "protocol" if revocation == "duplicate" else "closed"
        )
        assert partial.startswith(b'{"kind":"bash_result"')
        assert b"\n" not in partial
        assert len(witness_.policy.requests) == len(witness_.results) == 1
        assert (gate.checkout.path / "effects").read_text() == "one"
        assert not witness_.scoped.occupied
        assert peer.requests == []


@pytest.mark.asyncio
async def test_pi_bash_stop_after_shell_preparation_refuses_activation(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    first = requested_bash("printf marker > effect")
    async with (
        model_peer(responses=(first,)) as peer,
        bash_witness(installation, tmp_path, kora_capture) as witness_,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        baseline = gate_descriptors()
        effect = gate.checkout.path / "effect"
        checks = 0

        def before_activation() -> None:
            nonlocal checks
            checks += 1
            if checks == 2:
                assert witness_.scoped.occupied
                assert len(gate_descriptors()) > len(baseline)
                gate.stop()

        witness_.on_admission_check = before_activation

        with pytest.raises(BridgeRefused):
            await gate.prompt(PROMPT)
        await gate.release(natural=False)

        assert checks == 2
        assert not effect.exists()
        assert not witness_.scoped.occupied
        assert len(witness_.policy.requests) == 1
        assert witness_.results == []
        assert len(peer.requests) == 1
        gate.assert_reaped()


def control_wire(kind: str, nonce: str, **fields: str) -> bytes:
    return (
        json.dumps(
            {"kind": kind, "nonce": nonce, **fields}, separators=(",", ":")
        ).encode()
        + b"\n"
    )


async def read_native_bash_request(
    reader: asyncio.StreamReader, nonce: str, challenge: str
) -> JsonObject:
    for stage in ("start", "delta", "end"):
        frame = decode_strict_json(await reader.readuntil(b"\n"), MAX_USAGE_BYTES, 1)
        assert isinstance(frame, dict)
        assert frame["kind"] == "usage"
        assert frame["nonce"] == nonce
        assert frame["challenge"] == challenge
        assert frame["model"] == MODEL
        assert frame["response"] == 1
        assert frame["stage"] == stage
    request = decode_strict_json(await reader.readuntil(b"\n"), MAX_FRAME_BYTES, 1)
    assert isinstance(request, dict)
    return request


@pytest.mark.asyncio
@pytest.mark.parametrize("wrong_field", ["id", "call", "challenge", "activation"])
async def test_pi_bash_sdk_refuses_unbound_result(
    installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    wrong_field: str,
) -> None:
    response = requested_bash("touch effect")
    async with (
        model_peer(responses=(response,)) as peer,
        bash_witness(installation, tmp_path, kora_capture) as witness_,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        reader, writer = gate.streams
        challenge = new_operation_id()
        writer.write(
            control_wire("prompt", gate.nonce, text=PROMPT)
            + control_wire("activate", gate.nonce, challenge=challenge)
        )
        async with asyncio.timeout(5):
            request = await read_native_bash_request(reader, gate.nonce, challenge)
        assert request["kind"] == "bash_call"
        assert request["id"] == BASH_CALL_ID
        assert request["challenge"] == challenge
        operation = request["call"]
        assert isinstance(operation, str)
        result_fields = {
            "id": BASH_CALL_ID,
            "call": operation,
            "challenge": challenge,
            "result": '{"exit_code":0,"stdout":"fixture"}',
        }
        activation = new_operation_id()
        if wrong_field == "activation":
            activation = challenge
        else:
            result_fields[wrong_field] = new_operation_id()

        writer.write(
            control_wire("bash_result", gate.nonce, **result_fields)
            + control_wire("activate", gate.nonce, challenge=activation)
        )
        async with asyncio.timeout(5):
            refused = decode_strict_json(
                await reader.readuntil(b"\n"), MAX_FRAME_BYTES, 1
            )
        exit_status = await gate.release(natural=True)

        assert refused == {
            "kind": "failure",
            "code": "protocol",
            "nonce": gate.nonce,
            "challenge": challenge,
        }
        assert exit_status == 1
        assert len(peer.requests) == 1
        assert witness_.policy.requests == witness_.results == []
        assert witness_.dispatches == 0
        assert not (gate.checkout.path / "effect").exists()
        gate.assert_reaped()


class ReceiptBoundaryClock(SystemClock):
    def __init__(self) -> None:
        self._after_sample: Callable[[], None] | None = None

    def after_next_sample(self, action: Callable[[], None]) -> None:
        self._after_sample = action

    def monotonic_ns(self) -> int:
        observed = super().monotonic_ns()
        action, self._after_sample = self._after_sample, None
        if action is not None:
            asyncio.get_running_loop().call_soon(action)
        return observed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "condition",
    ["stale-challenge", "revoked-at-consumption", "revoked-before-classification"],
)
async def test_pi_bash_requires_current_terminal_authority(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, condition: str
) -> None:
    async with (
        bash_witness(installation, tmp_path, kora_capture) as witness_,
        model_peer() as peer,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)
        terminal_checked = asyncio.Event()
        resume_terminal = asyncio.Event()
        clock = ReceiptBoundaryClock()

        async def final_binding(revoked: asyncio.Future[None]) -> None:
            await gate.require_final_binding(revoked)
            terminal_checked.set()
            await resume_terminal.wait()

        async with prepared_channel(
            kora_capture,
            clock,
            require_binding=gate.require_binding,
            require_final_binding=final_binding,
            shell=gate.shell,
        ) as (channel, reader, streams, _):
            async with asyncio.timeout(5):
                pending = asyncio.create_task(channel.prompt(PROMPT))
                challenge = await control_challenge(streams[0], "prompt")
                reader.feed_data(bash_call_frame(challenge))
                result = decode_strict_json(
                    await streams[0].readline(), MAX_FRAME_BYTES, 1
                )
                activation = decode_strict_json(
                    await streams[0].readline(), MAX_FRAME_BYTES, 1
                )
                assert result == {
                    "kind": "bash_result",
                    "nonce": NONCE,
                    "challenge": challenge,
                    "call": "c" * 32,
                    "id": BASH_CALL_ID,
                    "result": '{"exit_code":0,"stdout":""}',
                }
                assert isinstance(activation, dict)
                terminal_challenge = activation["challenge"]
                assert isinstance(terminal_challenge, str)
                assert terminal_challenge not in (challenge, NONCE, "c" * 32)

                observed_challenge = (
                    challenge if condition == "stale-challenge" else terminal_challenge
                )
                if condition == "revoked-before-classification":
                    clock.after_next_sample(channel.revoke)
                    reader.feed_data(
                        control_wire("terminal", NONCE, challenge=observed_challenge)
                    )
                else:
                    reader.feed_data(bridge_reply("terminal", observed_challenge))
                if condition == "revoked-at-consumption":
                    streams[1].write_eof()
                    await terminal_checked.wait()
                    channel.revoke()
                resume_terminal.set()
                with pytest.raises(BridgeRefused) as refused:
                    await pending

        assert refused.value.code == (
            "protocol" if condition == "stale-challenge" else "closed"
        )
        assert terminal_checked.is_set() == (condition == "revoked-at-consumption")
        assert witness_.dispatches == 1
        assert (gate.checkout.path / "effects").read_text() == "one"
        assert not witness_.scoped.occupied
        assert peer.requests == []


@pytest.mark.asyncio
async def test_pi_bash_native_cutoff_refuses_late_continuation(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    command = "printf one >> effects"
    response = requested_bash(command)
    async with (
        model_peer(responses=(response, end_stream(MODEL))) as peer,
        bash_witness(installation, tmp_path, kora_capture) as witness_,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        reader, writer = gate.streams
        challenge = new_operation_id()
        writer.write(
            control_wire("prompt", gate.nonce, text=PROMPT)
            + control_wire("activate", gate.nonce, challenge=challenge)
        )
        async with asyncio.timeout(5):
            request = await read_native_bash_request(reader, gate.nonce, challenge)
        assert request["kind"] == "bash_call"
        assert request["nonce"] == gate.nonce
        assert request["id"] == BASH_CALL_ID
        assert request["command"] == command
        assert request["challenge"] == challenge
        operation = request["call"]
        assert isinstance(operation, str)
        assert gate.shell is not None
        result = await gate.shell.run(
            BashRequest(BASH_CALL_ID, operation, command),
            gate.cutoff_ns,
            lambda: not gate.stopped,
        )
        assert not witness_.scoped.occupied
        terminal_challenge = new_operation_id()
        writer.write(
            control_wire(
                "bash_result",
                gate.nonce,
                id=BASH_CALL_ID,
                call=operation,
                challenge=challenge,
                result=result,
            )
        )
        await writer.drain()
        await gate.clock.sleep_until(gate.cutoff_ns)

        writer.write(control_wire("activate", gate.nonce, challenge=terminal_challenge))
        async with asyncio.timeout(5):
            refused = decode_strict_json(
                await reader.readuntil(b"\n"), MAX_FRAME_BYTES, 1
            )
        exit_status = await gate.release(natural=True)

        assert refused == {
            "kind": "failure",
            "code": "prompt",
            "nonce": gate.nonce,
            "challenge": terminal_challenge,
        }
        assert exit_status == 1
        assert peer.connections == peer.header_count == len(peer.requests) == 1
        assert witness_.dispatches == 1
        assert (gate.checkout.path / "effects").read_text() == "one"
        assert not witness_.scoped.occupied
        gate.assert_reaped()


def write_peer(writer: asyncio.StreamWriter, content: bytes) -> None:
    endpoint = cast(socket.socket, writer.get_extra_info("socket"))
    assert os.write(endpoint.fileno(), content) == len(content)


@pytest.mark.asyncio
async def test_pi_bash_refuses_input_delivered_with_the_call(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    async with (
        bash_witness(installation, tmp_path, kora_capture) as witness_,
        model_peer() as peer,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)

        async with prepared_channel(kora_capture, SystemClock(), shell=gate.shell) as (
            channel,
            _,
            socket_peer,
            _,
        ):
            async with asyncio.timeout(5):
                pending = asyncio.create_task(channel.prompt(PROMPT))
                challenge = await control_challenge(socket_peer[0], "prompt")
                premature = usage_wire(challenge, response=2, input_tokens=10)
                write_peer(socket_peer[1], bash_call_frame(challenge) + premature)
                with pytest.raises(BridgeRefused) as refused:
                    await pending

        assert refused.value.code == "protocol"
        rows, usage = channel.usage_snapshot()
        assert rows == ()
        assert usage.observation_gap
        assert witness_.policy.requests == []
        assert witness_.dispatches == 0
        assert not (gate.checkout.path / "effects").exists()
        assert not witness_.scoped.occupied
        assert peer.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("arrival", ["partial-frame", "eof"])
async def test_pi_bash_fences_allow_against_delivered_pending_input(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, arrival: str
) -> None:
    policy_release = asyncio.Event()
    async with (
        bash_witness(
            installation, tmp_path, kora_capture, policy_release=policy_release
        ) as witness_,
        model_peer() as peer,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)

        async with prepared_channel(kora_capture, SystemClock(), shell=gate.shell) as (
            channel,
            _,
            socket_peer,
            _,
        ):
            async with asyncio.timeout(5):
                pending = asyncio.create_task(channel.prompt(PROMPT))
                challenge = await control_challenge(socket_peer[0], "prompt")
                write_peer(socket_peer[1], bash_call_frame(challenge))
                await witness_.policy.entered.wait()

                asyncio.get_running_loop().call_soon(policy_release.set)
                if arrival == "partial-frame":
                    write_peer(socket_peer[1], b"{")
                else:
                    socket_peer[1].write_eof()
                with pytest.raises(BridgeRefused) as refused:
                    await pending

        assert refused.value.code == (
            "protocol" if arrival == "partial-frame" else "closed"
        )
        assert witness_.policy.decisions == [PolicyDecision(True, "allowed")]
        assert witness_.dispatches == 0
        assert not (gate.checkout.path / "effects").exists()
        assert not witness_.scoped.occupied
        assert peer.requests == []


@pytest.mark.asyncio
async def test_pi_bash_fences_resumed_result_against_delivered_pending_input(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    clock = WriteObservationClock()
    recheck_entered = asyncio.Event()
    recheck_release = asyncio.Event()

    async def hold_recheck() -> None:
        recheck_entered.set()
        await recheck_release.wait()

    async with (
        bash_witness(installation, tmp_path, kora_capture) as witness_,
        model_peer() as peer,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)
        command = python_command(
            "from pathlib import Path; Path('effects').write_text('one'); "
            "print('x' * 6000)"
        )

        async with prepared_channel(
            kora_capture,
            clock,
            recheck_installation=hold_recheck,
            shell=gate.shell,
        ) as (channel, _, socket_peer, _):
            peer_reader, peer_writer = socket_peer
            assert isinstance(peer_reader, StdioReader)
            transport = peer_writer.transport
            assert isinstance(transport, asyncio.Transport)
            async with asyncio.timeout(5):
                pending = asyncio.create_task(channel.prompt(PROMPT))
                challenge = await control_challenge(peer_reader, "prompt")
                transport.pause_reading()
                write_peer(peer_writer, bash_call_frame(challenge, command=command))
                await clock.waiting.wait()
                transport.resume_reading()
                prefix = await peer_reader.readexactly(1024)
                await recheck_entered.wait()
                physically_written = peer_reader.received

                asyncio.get_running_loop().call_soon(recheck_release.set)
                write_peer(peer_writer, b"{")
                with pytest.raises(BridgeRefused) as refused:
                    await pending
                remainder = await peer_reader.read()

        assert refused.value.code == "protocol"
        assert prefix.startswith(b'{"kind":"bash_result"')
        assert b"\n" not in prefix + remainder
        assert peer_reader.received == physically_written
        assert witness_.dispatches == 1
        assert len(witness_.results) == 1
        assert (gate.checkout.path / "effects").read_text() == "one"
        assert not witness_.scoped.occupied
        assert peer.requests == []


@asynccontextmanager
async def files_witness(
    installation: PiInstallation,
    directory: Path,
    capture: Capture,
    chosen: PolicyLayers,
    *,
    protected: tuple[str, ...] = (),
    observer: ObservedBashPolicy | None = None,
    clock: Clock | None = None,
    barrier: VerifyBarrier | None = None,
    role: tuple[str, ...] = (),
) -> AsyncGenerator[tuple[PiGate, WitnessRead, ObservedBashPolicy]]:
    reaper = ReceiptReaper()
    with subreaper():
        reaper.start()
        try:
            async with witness(
                installation, directory, capture=capture, clock=clock, reaper=reaper
            ) as gate:
                selected = observer or ObservedBashPolicy()
                scoped = WitnessRead(
                    gate.checkout,
                    attempt=object(),
                    session=object(),
                    diagnostics=capture,
                    clock=gate.clock,
                    reaper=reaper,
                    barrier=barrier,
                    identities=None,
                    peer=role,
                    block_term=False,
                    substitute_registration=False,
                )
                gate.files = PiFileCalls(
                    selected,
                    context_for(capture),
                    chosen,
                    protected,
                    workspace(gate.checkout.path),
                    "graph.node",
                    scoped.stage_policy_file,
                )
                try:
                    yield gate, scoped, selected
                finally:
                    if barrier is not None:
                        barrier.proceed.set()
                    assert await scoped.settle(
                        gate.clock.monotonic_ns() + PROCESS_CLEANUP_NS
                    )
        finally:
            await reaper.stop()


@pytest.mark.asyncio
async def test_pi_files_preserve_empty_terminal_after_earlier_json(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    earlier: dict[str, object] = {"type": "text", "text": '{"earlier":true}'}
    responses = (
        leading_block(tool_stream(MODEL, "read", {"path": "fixture.txt"}), earlier),
        terminal_text_stream(""),
    )
    allowed = policy(allow=("Read",))
    chosen = layers(namespace=allowed, node=allowed)
    async with (
        files_witness(installation, tmp_path, kora_capture, chosen) as (
            gate,
            owner,
            observed,
        ),
        model_peer(responses=responses) as peer,
    ):
        target = gate.checkout.path / "fixture.txt"
        target.write_text("original file")
        await gate.start(peer.origin)
        registration = gate.owner.registration
        await gate.key(kora_capture)

        answer = await gate.prompt(PROMPT)
        result = await gate.release(natural=True)

        assert (answer, result) == ("", 0)
        assert registration is not None
        assert gate.owner.registration == registration
        assert len(peer.requests) == 2
        assert [request.tool for request in observed.requests] == ["Read"]
        (decision,) = observed.decisions
        assert decision.allow
        messages = peer.requests[1].document["messages"]
        assert isinstance(messages, list)
        assistant = messages[1]
        assert isinstance(assistant, dict)
        content = assistant["content"]
        assert isinstance(content, list)
        assert content[0] == earlier
        assert tool_result(peer.requests[1]) == {
            "type": "tool_result",
            "tool_use_id": "toolu_scripted_0",
            "content": "original file",
            "is_error": False,
        }
        (helper,) = owner.gates
        assert helper.closed
        assert not owner.occupied
        assert target.read_text() == "original file"
        gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize("checked", [False, True])
async def test_pi_files_use_real_policy_for_read_edit_and_creation(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, checked: bool
) -> None:
    chosen = (
        layers(
            namespace=policy(allow=("Read", "Edit(input file)", "Write(new file)")),
            node=policy(allow=("Read", "Edit(input file)", "Write(new file)")),
        )
        if checked
        else layers()
    )
    responses = (
        tool_stream(MODEL, "read", {"path": "@input\u2009file"}),
        tool_stream(
            MODEL,
            "edit",
            {
                "path": "input file",
                "edits": [{"oldText": "before", "newText": "after"}],
            },
            1,
        ),
        tool_stream(MODEL, "write", {"path": "new file", "content": "created"}, 2),
        end_stream(MODEL),
    )
    async with (
        files_witness(installation, tmp_path, kora_capture, chosen) as (
            gate,
            scoped,
            observed_policy,
        ),
        model_peer(responses=responses) as peer,
    ):
        input_file = gate.checkout.path / "input file"
        marker = "pi-read-masked-fixture-credential"
        kora_capture.scope.admit(marker)
        input_file.write_text(f"before\n{marker}\n")
        created = gate.checkout.path / "new file"

        await gate.start(peer.origin)
        await gate.key(kora_capture)
        try:
            answer = await gate.prompt(PROMPT)
        except BridgeRefused as error:
            raise AssertionError(
                (error.code, len(peer.requests), len(observed_policy.requests))
            ) from error
        result = await gate.release(natural=True)

        assert (answer, result) == ("done", 0)
        gate.assert_reaped()
        assert not scoped.occupied
        assert input_file.read_text() == f"after\n{marker}\n"
        assert created.read_text() == "created"
        assert [request.tool for request in observed_policy.requests] == [
            "Read",
            "Edit",
            "Write",
        ]
        assert [request.arguments for request in observed_policy.requests] == [
            {"file_path": "input file"},
            {"file_path": "input file"},
            {"file_path": "new file"},
        ]
        assert observed_policy.decisions == [PolicyDecision(True, "allowed")] * 3
        assert len(peer.requests) == 4
        assert all(request.authorized for request in peer.requests)
        tools = peer.requests[0].document["tools"]
        assert isinstance(tools, list)
        assert [tool["name"] for tool in tools if isinstance(tool, dict)] == [
            "read",
            "edit",
            "write",
        ]
        assert [tool_result(request) for request in peer.requests[1:]] == [
            {
                "type": "tool_result",
                "tool_use_id": "toolu_scripted_0",
                "content": "before\n[redacted]\n",
                "is_error": False,
            },
            {
                "type": "tool_result",
                "tool_use_id": "toolu_scripted_1",
                "content": "File operation applied.",
                "is_error": False,
            },
            {
                "type": "tool_result",
                "tool_use_id": "toolu_scripted_2",
                "content": "File operation applied.",
                "is_error": False,
            },
        ]
        diagnostics = kora_capture.finish()
        assert (
            sum(
                record.get("event") == "runtime.local.scoped_file"
                for record in diagnostics
            )
            == 3
        )
        for private in (
            marker,
            FIXTURE_KEY,
            "input file",
            "new file",
            "before",
            "after",
            "created",
        ):
            assert private not in repr(diagnostics)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "blocked",
    ["lexical", "resolved", "protected-lexical", "protected-resolved", "node"],
)
async def test_pi_files_deliver_fixed_denial_and_require_new_policy_decision(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, blocked: str
) -> None:
    subject = (
        "alias.txt"
        if blocked.endswith("lexical") or blocked == "node"
        else "private.txt"
    )
    protected = (subject,) if blocked.startswith("protected-") else ()
    denied = () if protected else (f"Write({subject})",)
    chosen = (
        layers(
            namespace=policy(allow=("Write",)),
            node=policy(allow=("Write",), deny=denied),
        )
        if blocked == "node"
        else layers(namespace=policy(deny=denied), node=policy(allow=("Write",)))
    )
    responses = (
        tool_stream(MODEL, "write", {"path": "alias.txt", "content": "denied change"}),
        tool_stream(
            MODEL, "write", {"path": "public.txt", "content": "accepted change"}, 1
        ),
        end_stream(MODEL),
    )
    async with (
        files_witness(
            installation, tmp_path, kora_capture, chosen, protected=protected
        ) as (gate, scoped, observed_policy),
        model_peer(responses=responses) as peer,
    ):
        private = gate.checkout.path / "private.txt"
        private.write_text("keep original")
        alias = gate.checkout.path / "alias.txt"
        alias.symlink_to(private.name)

        await gate.start(peer.origin)
        await gate.key(kora_capture)
        try:
            answer = await gate.prompt(PROMPT)
        except BridgeRefused as error:
            raise AssertionError(
                (error.code, len(peer.requests), len(observed_policy.requests))
            ) from error
        result = await gate.release(natural=True)

        assert (answer, result) == ("done", 0)
        assert not scoped.occupied
        gate.assert_reaped()
        assert private.read_text() == "keep original"
        assert alias.readlink() == Path(private.name)
        assert (gate.checkout.path / "public.txt").read_text() == "accepted change"
        assert [decision.allow for decision in observed_policy.decisions] == [
            False,
            True,
        ]
        if blocked == "node":
            assert observed_policy.decisions[0].reason == "node.deny.0"
        assert len(peer.requests) == 3
        assert tool_result(peer.requests[1]) == {
            "type": "tool_result",
            "tool_use_id": "toolu_scripted_0",
            "content": "File tool denied by policy.",
            "is_error": True,
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    ["tilde", "escape", "unsupported", "hard-link", "credential", "missing-parent"],
)
async def test_pi_files_refuse_invalid_actions_before_continuation(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, kind: str
) -> None:
    name, content = {
        "tilde": ("~/input.txt", "replacement"),
        "escape": ("../input.txt", "replacement"),
        "unsupported": ("directory", "replacement"),
        "hard-link": ("hard-link.txt", "replacement"),
        "credential": ("input.txt", "encode-qualified-registered-secret"),
        "missing-parent": ("missing/input.txt", "replacement"),
    }[kind]
    kora_capture.scope.admit("encode-qualified-registered-secret")
    chosen = layers(node=policy(allow=("Write",)))
    responses = (tool_stream(MODEL, "write", {"path": name, "content": content}),)
    async with (
        files_witness(installation, tmp_path, kora_capture, chosen) as (
            gate,
            scoped,
            observed_policy,
        ),
        model_peer(responses=responses) as peer,
    ):
        original = gate.checkout.path / "input.txt"
        original.write_text("keep original")
        (gate.checkout.path / "directory").mkdir()
        if kind == "hard-link":
            os.link(original, gate.checkout.path / "hard-link.txt")
        original_inventory = frozenset(gate.checkout.path.iterdir())
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        with pytest.raises(BridgeRefused):
            await gate.prompt(PROMPT)
        await gate.release(natural=False)

        gate.assert_reaped()
        assert not scoped.occupied
        assert len(peer.requests) == 1
        assert original.read_text() == "keep original"
        assert frozenset(gate.checkout.path.iterdir()) == original_inventory
        if kind in ("tilde", "escape", "credential"):
            assert observed_policy.requests == []
        diagnostics = repr(kora_capture.finish())
        assert "encode-qualified-registered-secret" not in diagnostics
        assert FIXTURE_KEY not in diagnostics


@pytest.mark.asyncio
async def test_pi_files_refuse_a_dangling_link_under_a_write_path_rule(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    chosen = layers(node=policy(allow=("Write(fixture-*.txt)",)))
    responses = (
        tool_stream(MODEL, "write", {"path": "fixture-link.txt", "content": "discard"}),
    )
    async with (
        files_witness(installation, tmp_path, kora_capture, chosen) as (
            gate,
            owner,
            observed,
        ),
        model_peer(responses=responses) as peer,
    ):
        link = gate.checkout.path / "fixture-link.txt"
        target = gate.checkout.path / "fixture-destination.txt"
        link.symlink_to(target.name)
        original = FixtureFiles(gate.checkout.path)
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        with pytest.raises(BridgeRefused):
            await gate.prompt(PROMPT)
        await gate.release(natural=False)

        assert [request.arguments for request in observed.requests] == [
            {"file_path": link.name}
        ]
        assert observed.decisions == [PolicyDecision(False, "argument_invalid")]
        assert owner.gates == []
        assert not owner.occupied
        assert len(peer.requests) == 1
        assert link.readlink() == Path(target.name)
        assert not target.exists()
        original.assert_unchanged()
        gate.assert_reaped()

    assert not (tmp_path / "role").exists()


class MissingFileReceiptPolicy(ObservedBashPolicy):
    async def decide(
        self,
        request: ToolCallRequest,
        layers: PolicyLayers,
        protected_paths: tuple[str, ...],
        ctx: ProtocolContext,
    ) -> PolicyDecision:
        self.requests.append(request)
        return PolicyDecision(allow=True, reason="allowed")


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [True, False])
async def test_pi_files_refuse_missing_or_cancelled_decision(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, missing: bool
) -> None:
    policy_wait = asyncio.Event()
    observer = (
        MissingFileReceiptPolicy() if missing else ObservedBashPolicy(policy_wait)
    )
    responses = (
        tool_stream(MODEL, "write", {"path": "untouched.txt", "content": "staged"}),
    )
    async with (
        files_witness(
            installation, tmp_path, kora_capture, layers(), observer=observer
        ) as (gate, scoped, observed_policy),
        model_peer(responses=responses) as peer,
    ):
        destination = gate.checkout.path / "untouched.txt"
        destination.write_text("original")
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        async with asyncio.TaskGroup() as tasks:

            async def refused_prompt() -> None:
                with pytest.raises(BridgeRefused):
                    await gate.prompt(PROMPT)

            tasks.create_task(refused_prompt())
            if not missing:
                async with asyncio.timeout(5):
                    await observed_policy.entered.wait()
                gate.stop()
        await gate.release(natural=False)

        assert len(observed_policy.requests) == 1
        assert observed_policy.cancelled.is_set() is not missing
        assert destination.read_text() == "original"
        assert len(peer.requests) == 1
        assert not scoped.occupied
        gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["spelling", "existing-key", "parent-key"])
async def test_pi_file_owner_refuses_nonmatching_prepared_proof(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, mismatch: str
) -> None:
    async with files_witness(installation, tmp_path, kora_capture, layers()) as (
        gate,
        scoped,
        _,
    ):
        own = gate.checkout.path / "work"
        unrelated = gate.checkout.path / "unrelated"
        own.mkdir()
        unrelated.mkdir()
        original = own / "original.txt"
        original.write_text("keep original")
        other = unrelated / "original.txt"
        other.write_text("keep unrelated")
        absent = mismatch == "parent-key"
        target = "work/fresh.txt" if absent else "work/original.txt"
        observed = {
            "spelling": original,
            "existing-key": other,
            "parent-key": unrelated,
        }[mismatch].stat()
        spelling = "work/another.txt" if mismatch == "spelling" else target
        proof = PolicyPathEvidence(
            target,
            spelling,
            (observed.st_dev, observed.st_ino, observed.st_uid),
            "fresh.txt" if absent else None,
        )
        dispatch = scoped.stage_policy_file(
            "write", target, {"path": target, "content": "discard"}
        )

        with pytest.raises(PolicyFileRefused):
            await dispatch(proof, gate.cutoff_ns, lambda: True, None)

        assert original.read_text() == "keep original"
        assert other.read_text() == "keep unrelated"
        assert not (own / "fresh.txt").exists()
        assert not (unrelated / "fresh.txt").exists()
        assert not (own / "another.txt").exists()
        assert not scoped.occupied


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bound", ["call-count", "request-body", "response-total", "terminal-model"]
)
async def test_pi_files_stop_at_exchange_bounds(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, bound: str
) -> None:
    first = tool_stream(MODEL, "read", {"path": "bounded.txt"})
    responses = {
        "call-count": tuple(
            tool_stream(MODEL, "read", {"path": "bounded.txt"}, n) for n in range(4)
        ),
        "request-body": (
            leading_block(first, {"type": "text", "text": "x" * 254_500}),
        ),
        "response-total": (pad_with_comments(first, MODEL_BYTES), end_stream(MODEL)),
        "terminal-model": (first, end_stream("claude-sonnet-other")),
    }[bound]
    assert all(len(response) <= MODEL_BYTES for response in responses)
    async with (
        files_witness(installation, tmp_path, kora_capture, layers()) as (
            gate,
            scoped,
            checked,
        ),
        model_peer(responses=responses) as peer,
    ):
        body = "a" * 8192
        fixture = gate.checkout.path / "bounded.txt"
        fixture.write_text(body)
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        with pytest.raises(BridgeRefused):
            await gate.prompt(PROMPT)
        await gate.release(natural=False)

        requests, decisions = {
            "call-count": (4, 3),
            "request-body": (1, 1),
            "response-total": (2, 1),
            "terminal-model": (2, 1),
        }[bound]
        assert peer.header_count == requests
        assert len(checked.decisions) == decisions
        assert fixture.read_text() == body
        assert not scoped.occupied
        gate.assert_reaped()


@pytest.mark.asyncio
async def test_pi_files_preserve_settled_effect_when_reply_is_lost(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    effect = asyncio.Event()
    hold = asyncio.Event()
    chosen = layers()
    responses = (
        tool_stream(MODEL, "write", {"path": "saved.txt", "content": "saved once"}),
    )
    async with (
        files_witness(installation, tmp_path, kora_capture, chosen) as (
            gate,
            scoped,
            checked,
        ),
        model_peer(responses=responses) as peer,
    ):

        def stage(name: PolicyFileTool, path: str, action: JsonObject) -> FileOperation:
            dispatch = scoped.stage_policy_file(name, path, action)

            async def hold_reply(
                evidence: PolicyFileEvidence,
                cutoff: int,
                current: Callable[[], bool],
                bind_stop: FileStopBinding | None,
            ) -> str:
                result = await dispatch(evidence, cutoff, current, bind_stop)
                effect.set()
                await hold.wait()
                return result

            return hold_reply

        gate.files = PiFileCalls(
            checked,
            context_for(kora_capture),
            chosen,
            (),
            workspace(gate.checkout.path),
            "graph.node",
            stage,
        )
        destination = gate.checkout.path / "saved.txt"
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        async def refused_prompt() -> None:
            with pytest.raises(BridgeRefused):
                await gate.prompt(PROMPT)

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(refused_prompt())
            async with asyncio.timeout(5):
                await effect.wait()
            gate.stop()
        await gate.release(natural=False)

        assert destination.read_text() == "saved once"
        assert len(checked.decisions) == 1
        assert len(peer.requests) == 1
        assert not scoped.occupied
        gate.assert_reaped()


@pytest.mark.asyncio
async def test_pi_file_owner_consumes_staged_action_once(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    async with files_witness(installation, tmp_path, kora_capture, layers()) as (
        gate,
        scoped,
        _,
    ):
        target = "owned.txt"
        action: JsonObject = {"path": target, "content": "accepted once"}
        dispatch = scoped.stage_policy_file("write", target, action)

        result = await dispatch("by_name", gate.cutoff_ns, lambda: True, None)
        with pytest.raises(PolicyFileRefused):
            await dispatch("by_name", gate.cutoff_ns, lambda: True, None)

        assert result == "File operation applied."
        assert (gate.checkout.path / target).read_text() == "accepted once"
        assert not scoped.occupied
        assert (
            sum(
                record.get("event") == "runtime.local.scoped_file"
                for record in kora_capture.finish()
            )
            == 1
        )


def test_pi_policy_absence_requires_the_observed_physical_parent(
    tmp_path: Path,
) -> None:
    selected = tmp_path / "selected"
    other = tmp_path / "other"
    selected.mkdir()
    other.mkdir()
    expected = selected.stat()
    (selected / "occupied.txt").write_text("original")
    budget = Fuel(1_000_000)
    descriptors = gate_descriptors()

    absent = checked_absence(str(selected), "new.txt", expected, budget, 2)
    with pytest.raises(ArgumentInvalid):
        checked_absence(str(other), "new.txt", expected, budget, 2)
    with pytest.raises(ArgumentInvalid):
        checked_absence(str(selected), "occupied.txt", expected, budget, 2)

    assert (absent.st_dev, absent.st_ino) == (expected.st_dev, expected.st_ino)
    assert not (selected / "new.txt").exists()
    assert not (other / "new.txt").exists()
    assert (selected / "occupied.txt").read_text() == "original"

    assert gate_descriptors() == descriptors


def test_pi_policy_refuses_inconsistent_link_observations(tmp_path: Path) -> None:
    for name in ("first", "second"):
        (tmp_path / name).symlink_to("fixture.txt")
    first = (tmp_path / "first").lstat()
    second = (tmp_path / "second").lstat()

    equal = same_link(first, (tmp_path / "first").lstat())
    different = same_link(first, second)

    assert equal
    assert not different
    assert not same_link(first, None)


def test_pi_file_history_checks_encoded_bytes_and_preserves_capacity() -> None:
    path = "/" + "/".join(["\\" * 203] * 20) + "/file.txt"
    action = canonical_bytes({"path": path}).decode()
    values: list[JsonObject] = []
    for index in range(3):
        id_ = f"toolu_scripted_{index}"
        values.extend(
            (
                {
                    "kind": "file_call",
                    "id": id_,
                    "name": "read",
                    "call": f"{index:032x}",
                    "action": action,
                },
                {"id": id_, "text": "\x01" * 8191 + "a", "isError": False},
            )
        )
    room = MAX_HISTORY_BYTES - len(canonical_bytes({"prompt": ""})) - 2
    room -= sum(len(canonical_bytes(value)) + 1 for value in values)
    prompt = "\\" * (room // 2) + "a" * (room % 2)
    assert 0 < len(prompt.encode()) <= MAX_PROMPT_BYTES
    wire = canonical_bytes({"kind": "prompt", "nonce": NONCE, "text": prompt})
    assert len(wire) + 1 <= MAX_FRAME_BYTES
    history = FileHistory(prompt)

    for value in values[:-1]:
        history.retain(value)
    with pytest.raises(BridgeRefused):
        history.retain({**values[-1], "text": "\x01" * 8192})
    history.retain(values[-1])
    with pytest.raises(BridgeRefused):
        history.retain({})


@pytest.mark.asyncio
async def test_pi_files_refuse_real_policy_evidence_for_another_static_parent(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    chosen = layers(node=policy(allow=("Write",)))
    responses = (
        tool_stream(MODEL, "write", {"path": "file.txt", "content": "discard"}),
    )
    async with (
        files_witness(installation, tmp_path, kora_capture, chosen) as (
            gate,
            owner,
            observed,
        ),
        model_peer(responses=responses) as peer,
    ):
        unrelated = gate.checkout.path / "unrelated"
        unrelated.mkdir()
        gate.files = PiFileCalls(
            observed,
            context_for(kora_capture),
            chosen,
            (),
            workspace(unrelated),
            "graph.node",
            owner.stage_policy_file,
        )
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        with pytest.raises(BridgeRefused):
            await gate.prompt(PROMPT)
        await gate.release(natural=False)

        assert observed.decisions == [PolicyDecision(True, "allowed")]
        assert len(peer.requests) == 1
        assert not (unrelated / "file.txt").exists()
        assert not (gate.checkout.path / "file.txt").exists()
        assert not owner.occupied
        gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "same_object", [True, False], ids=["resolved-name", "physical-key"]
)
async def test_pi_files_refuse_real_policy_evidence_for_another_static_binding(
    installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    same_object: bool,
) -> None:
    chosen = layers(node=policy(allow=("Write",)))
    responses = (
        tool_stream(MODEL, "write", {"path": "alias.txt", "content": "discard"}),
    )
    async with (
        files_witness(installation, tmp_path, kora_capture, chosen) as (
            gate,
            owner,
            observed,
        ),
        model_peer(responses=responses) as peer,
    ):
        checkout = gate.checkout.path
        policy_root = checkout.parent
        checked_name = (
            f"{checkout.name}/contents.txt" if same_object else "contents.txt"
        )
        checked_target = policy_root / checked_name
        prepared_target = checkout / "contents.txt"
        contents = {prepared_target: "original runtime contents"}
        if not same_object:
            contents[checked_target] = "original policy contents"
        for target, original in contents.items():
            target.write_text(original)
        aliases = {
            checkout / "alias.txt": "contents.txt",
            policy_root / "alias.txt": checked_name,
        }
        for alias, spelling in aliases.items():
            alias.symlink_to(spelling)
        checked = checked_target.stat()
        prepared = prepared_target.stat()
        checked_key = (checked.st_dev, checked.st_ino, checked.st_uid)
        prepared_key = (prepared.st_dev, prepared.st_ino, prepared.st_uid)
        received: list[PolicyFileEvidence] = []

        def stage(
            name: PolicyFileTool, path: str, arguments: JsonObject
        ) -> FileOperation:
            execute = owner.stage_policy_file(name, path, arguments)

            async def record(
                evidence: PolicyFileEvidence,
                cutoff: int,
                current: Callable[[], bool],
                bind_stop: FileStopBinding | None,
            ) -> str:
                received.append(evidence)
                return await execute(evidence, cutoff, current, bind_stop)

            return record

        gate.files = PiFileCalls(
            observed,
            context_for(kora_capture),
            chosen,
            (),
            workspace(policy_root),
            "graph.node",
            stage,
        )
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        with pytest.raises(BridgeRefused):
            await gate.prompt(PROMPT)
        await gate.release(natural=False)
        assert await owner.settle(gate.clock.monotonic_ns() + PROCESS_CLEANUP_NS)

        assert observed.decisions == [PolicyDecision(True, "allowed")]
        assert received == [
            PolicyPathEvidence("alias.txt", checked_name, checked_key, None)
        ]
        assert (checked_key == prepared_key) is same_object
        assert (checked_name != "contents.txt") is same_object
        assert {path: path.read_text() for path in contents} == contents
        assert {path: str(path.readlink()) for path in aliases} == aliases
        for target, initial in ((prepared_target, prepared), (checked_target, checked)):
            after = target.stat()
            assert (after.st_dev, after.st_ino, after.st_mtime_ns) == (
                initial.st_dev,
                initial.st_ino,
                initial.st_mtime_ns,
            )
        assert len(peer.requests) == 1
        assert not owner.occupied
        (child,) = owner.gates
        assert child.closed
        gate.assert_reaped()
        (refusal,) = [
            row
            for row in kora_capture.finish()
            if row.get("event") == "runtime.local.scoped_file"
        ]
        assert refusal["outcome"] == "rejected"
        assert refusal["effect"] == "unissued"
        assert refusal["issued"] is False
        assert refusal["released"] is True


@pytest.mark.asyncio
async def test_pi_files_require_complete_provider_response_before_dispatch(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    responses = (tool_stream(MODEL, "read", {"path": "fixture.txt"}),)
    async with (
        files_witness(installation, tmp_path, kora_capture, layers()) as (
            gate,
            owner,
            observed,
        ),
        model_peer(responses=responses, interrupted=True) as peer,
    ):
        target = gate.checkout.path / "fixture.txt"
        target.write_text("original")
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        with pytest.raises(BridgeRefused):
            await gate.prompt(PROMPT)
        await gate.release(natural=False)

        assert observed.requests == []
        assert owner.gates == []
        assert len(peer.requests) == 1
        assert target.read_text() == "original"
        gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "boundary", ["prepared", "terminal", "registered", "registered-original"]
)
async def test_pi_file_stop_and_prepare_keep_original_ownership(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, boundary: str
) -> None:
    barrier = (
        None
        if boundary == "terminal"
        else VerifyBarrier(2 if boundary == "prepared" else 1)
    )
    role = ("-c", HOLD_REVALIDATION) if boundary == "terminal" else ()
    content = "owned-fixture-late-credential"
    name = "owned-file-after-staging.txt"
    path = f"@{name}" if boundary == "registered-original" else name
    marker = path if boundary == "registered-original" else content
    responses = (tool_stream(MODEL, "write", {"path": path, "content": content}),)
    async with (
        files_witness(
            installation, tmp_path, kora_capture, layers(), barrier=barrier, role=role
        ) as (gate, owner, observed),
        model_peer(responses=responses) as peer,
    ):
        target = gate.checkout.path / name
        target.write_text("original")
        hold = gate.checkout.path / "held-revalidation"
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        pending = asyncio.create_task(gate.prompt(PROMPT))
        try:
            async with asyncio.timeout(5):
                if barrier is None:
                    await until(hold.exists)
                else:
                    await barrier.passed.wait()
            assert owner.occupied
            if boundary.startswith("registered"):
                kora_capture.scope.admit(marker)
            elif boundary == "terminal":
                pending.cancel()
            else:
                active = owner.observe_operation()
                assert active is not None
                gate.stop()
                assert active.stopped.is_set()
                assert not active.issued
        finally:
            if barrier is not None:
                barrier.proceed.set()
        with pytest.raises(
            asyncio.CancelledError if boundary == "terminal" else BridgeRefused
        ):
            await pending
        assert await owner.settle(gate.clock.monotonic_ns() + PROCESS_CLEANUP_NS)
        await gate.release(natural=False)

        assert target.read_text() == "original"
        assert observed.decisions == [PolicyDecision(True, "allowed")]
        assert len(peer.requests) == 1
        assert not owner.occupied
        (child,) = owner.gates
        assert child.closed
        gate.assert_reaped()
        diagnostics = kora_capture.finish()
        (record,) = [
            row
            for row in diagnostics
            if row.get("event") == "runtime.local.scoped_file"
        ]
        assert record["issued"] is (boundary == "terminal")
        assert record["effect"] == ("unknown" if boundary == "terminal" else "unissued")
        assert record["outcome"] == (
            "rejected" if boundary.startswith("registered") else "lost"
        )
        assert record["released"] is True
        assert marker not in repr(diagnostics)


class LateReadPolicy(ObservedBashPolicy):
    def __init__(self, release: asyncio.Event, clock: ReceiptWaitClock) -> None:
        super().__init__(release)
        self.clock = clock

    async def decide(
        self,
        request: ToolCallRequest,
        layers: PolicyLayers,
        protected_paths: tuple[str, ...],
        ctx: ProtocolContext,
    ) -> PolicyDecision:
        decision = await super().decide(request, layers, protected_paths, ctx)
        self.clock.expire()
        return decision


class StaleReadPolicy(ObservedBashPolicy):
    def __init__(self, release: asyncio.Event) -> None:
        super().__init__()
        self.stale_entered = asyncio.Event()
        self.stale_release = release
        self.previous: ProtocolContext | None = None

    async def decide(
        self,
        request: ToolCallRequest,
        layers: PolicyLayers,
        protected_paths: tuple[str, ...],
        ctx: ProtocolContext,
    ) -> PolicyDecision:
        previous, self.previous = self.previous, ctx
        if previous is not None:
            self.stale_entered.set()
            await self.stale_release.wait()
        return await super().decide(request, layers, protected_paths, previous or ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt", ["late", "stale"])
async def test_pi_files_refuse_late_or_stale_allow_for_read(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, receipt: str
) -> None:
    clock = ReceiptWaitClock()
    release = asyncio.Event()
    observer = (
        LateReadPolicy(release, clock)
        if receipt == "late"
        else StaleReadPolicy(release)
    )
    entered = (
        observer.stale_entered
        if isinstance(observer, StaleReadPolicy)
        else observer.entered
    )
    steps = 1 if receipt == "late" else 2
    responses = tuple(
        tool_stream(MODEL, "read", {"path": "file.txt"}, index)
        for index in range(steps)
    )
    async with (
        files_witness(
            installation,
            tmp_path,
            kora_capture,
            layers(),
            observer=observer,
            clock=clock,
        ) as (gate, owner, observed),
        model_peer(responses=responses) as peer,
    ):
        clock.observe(gate.cutoff_ns)
        target = gate.checkout.path / "file.txt"
        target.write_text("original")
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        async def run_prompt() -> None:
            with pytest.raises(BridgeRefused) as refused:
                await gate.prompt(PROMPT)
            if receipt == "late":
                assert refused.value.code == "deadline"

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(run_prompt())
            async with asyncio.timeout(5):
                await entered.wait()
            release.set()
        await gate.release(natural=False)

        assert observed.decisions == [PolicyDecision(True, "allowed")] * steps
        assert len(peer.requests) == steps
        assert len(owner.gates) == steps - 1
        assert target.read_text() == "original"
        assert not owner.occupied
        gate.assert_reaped()


class SettledMcpBridge(BridgeChannel):
    observe: Callable[[str], None] | None = None
    _sending_result: bool = False

    async def _send(
        self,
        kind: str,
        require_current: Callable[[], None] | None = None,
        /,
        **fields: str,
    ) -> None:
        if kind == "mcp_result":
            self._sending_result = True
        if (
            self._sending_result
            and require_current is not None
            and self.observe is not None
        ):
            observe = self.observe

            def guarded() -> None:
                require_current()
                observe(kind)

            await super()._send(kind, guarded, **fields)
        else:
            await super()._send(kind, require_current, **fields)
        if kind == "activate":
            self._sending_result = False


@dataclass(frozen=True)
class McpQualification:
    gate: PiGate
    peer: McpWitnessPeer
    scope: CallScope
    decisions: list[tuple[ToolCallRequest, BoundPolicy]]

    def assert_exact_decision(self) -> ToolCallRequest:
        assert len(self.decisions) == 1
        request, _ = self.decisions[0]
        assert request == ToolCallRequest(
            harness="pi",
            tool=MCP_WITNESS_TOOL,
            tool_use_id=BASH_CALL_ID,
            agent_id=None,
            arguments={},
            workspace=self.scope.workspace,
            node_path=self.scope.node_path,
        )
        return request


@asynccontextmanager
async def mcp_witness(
    selected: PiInstallation,
    directory: Path,
    capture: Capture,
    mode: MODE = "allow",
    *,
    deny: bool = False,
    hold_write: bool = False,
    launch_barrier: McpLaunchBarrier | None = None,
) -> AsyncGenerator[McpQualification]:
    async with witness(selected, directory, capture=capture) as gate:
        peer = McpWitnessPeer(
            selected,
            directory.resolve() / "mcp-role",
            gate.clock,
            mode,
            hold_write=hold_write,
            launch_barrier=launch_barrier,
        )
        chosen = layers(
            namespace=policy(deny=(MCP_WITNESS_TOOL,) if deny else ()),
            node=policy(allow=(MCP_WITNESS_TOOL,)),
        )
        scope = CallScope(
            "pi",
            workspace(gate.checkout.path),
            "graph.node",
            chosen,
            ("protected/**",),
            False,
        )
        requests: list[tuple[ToolCallRequest, BoundPolicy]] = []

        def bound(request: ToolCallRequest) -> PolicyClient:
            provider = BoundPolicy(McpWitnessPolicy(request), context_for(capture))
            requests.append((request, provider))
            return provider

        gate.mcp_call = PiMcpWitnessCall(scope, bound, peer.dispatch, gate.clock)
        gate.channel_type = SettledMcpBridge
        try:
            yield McpQualification(gate, peer, scope, requests)
        finally:
            if not gate.closed:
                gate.stop()
            if launch_barrier is not None:
                launch_barrier.release.set()
            await peer.close()


def mcp_responses() -> tuple[bytes, ...]:
    return (tool_stream(MODEL, MCP_WITNESS_TOOL, {}), end_stream(MODEL, 1))


def assert_mcp_diagnostics(
    capture: Capture,
    caplog: pytest.LogCaptureFixture,
    gate: PiGate,
    events: tuple[str, ...],
) -> None:
    records = capture.finish()
    log = tuple(
        record.get("event")
        for record in records
        if str(record.get("event")).startswith("policy.allow_deny.")
    )
    assert log == events
    diagnostics = repr(records) + capture.reader.data.decode() + caplog.text
    for excluded in (
        FIXTURE_KEY,
        AMBIENT,
        PROMPT,
        str(gate.checkout.path),
        BASH_CALL_ID,
        MCP_WITNESS_TOOL,
        RESULT,
        STDERR,
        MALFORMED.decode().strip(),
        "pi-mcp-workspace-canary",
        "SCEDX",
        "jsonrpc",
        "message_start",
        "ValidationError",
        "CONNECTION_CLOSED",
    ):
        assert excluded not in diagnostics


@pytest.mark.asyncio
async def test_pi_mcp_witness_allows_once(
    mcp_witness_installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="mcp")
    async with (
        mcp_witness(mcp_witness_installation, tmp_path, kora_capture, "hold") as run,
        model_peer(responses=mcp_responses()) as model,
    ):
        gate, peer = run.gate, run.peer
        (gate.checkout.path / "fixture").write_text("pi-mcp-workspace-canary")
        await gate.start(model.origin)
        await gate.key(kora_capture)
        assert isinstance(gate.channel, SettledMcpBridge)
        release_at: list[tuple[str, bool]] = []

        def at_boundary(where: str) -> None:
            release_at.append((where, peer.settled))
            if peer.settled:
                peer.assert_reaped()

        def at_request(index: int) -> None:
            if index != 0:
                at_boundary("provider")

        gate.channel.observe = at_boundary
        model.observe_request = at_request
        async with asyncio.TaskGroup() as tasks:
            reply = tasks.create_task(gate.prompt(PROMPT))
            async with asyncio.timeout(5):
                await peer.result_observed.wait()
                await peer.exit_held.wait()
            assert peer.process is not None
            assert peer.process.returncode is None
            assert peer.receipt == b"SCED"
            assert not peer.settled
            assert release_at == []
            assert len(model.requests) == 1
            assert not reply.done()
            peer.release_barrier()

        assert reply.result() == "done"
        assert release_at == [
            ("mcp_result", True),
            ("activate", True),
            ("provider", True),
        ]
        assert peer.stdin is not None
        assert peer.stdin.written == [
            "initialize",
            "notifications/initialized",
            "tools/list",
            "tools/call",
        ]
        assert peer.receipt == b"SCEDX"
        assert len(model.requests) == 2
        for request in model.requests:
            assert request.authorized
            tools = request.document["tools"]
            assert isinstance(tools, list)
            assert len(tools) == 1
            tool = tools[0]
            assert isinstance(tool, dict)
            assert tool["name"] == MCP_WITNESS_TOOL
            assert tool["description"] == DESCRIPTION
            assert tool["input_schema"] == {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            }
        assert tool_result(model.requests[1]) == {
            "type": "tool_result",
            "tool_use_id": BASH_CALL_ID,
            "content": RESULT,
            "is_error": False,
        }
        request = run.assert_exact_decision()
        provider = run.decisions[0][1]
        with pytest.raises(KoraProtocolError) as refused:
            await provider.decide(request, run.scope.layers, run.scope.protected_paths)
        assert refused.value.code == "policy_harness_unsupported"
        assert await gate.release(natural=True) == 0
        gate.assert_reaped()
        assert_mcp_diagnostics(
            kora_capture,
            caplog,
            gate,
            ("policy.allow_deny.allowed", "policy.allow_deny.refused"),
        )


@pytest.mark.asyncio
async def test_pi_mcp_witness_denial_prevents_call(
    mcp_witness_installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with (
        mcp_witness(mcp_witness_installation, tmp_path, kora_capture, deny=True) as run,
        model_peer(responses=mcp_responses()) as model,
    ):
        gate, peer = run.gate, run.peer
        await gate.start(model.origin)
        await gate.key(kora_capture)
        assert await gate.prompt(PROMPT) == "done"
        assert len(model.requests) == 2
        assert tool_result(model.requests[1]) == {
            "type": "tool_result",
            "tool_use_id": BASH_CALL_ID,
            "content": POLICY_DENIED,
            "is_error": True,
        }
        run.assert_exact_decision()
        assert peer.process is None
        assert peer.stdin is None
        assert peer.receipt == b""
        assert await gate.release(natural=True) == 0
        gate.assert_reaped()
        assert_mcp_diagnostics(
            kora_capture, caplog, gate, ("policy.allow_deny.denied",)
        )
        assert "namespace.deny.0" in repr(kora_capture.finish())


async def stopped_mcp_prompt(gate: PiGate) -> None:
    with pytest.raises(BridgeRefused) as refused:
        await gate.prompt(PROMPT)
    assert refused.value.code in ("closed", "stopped")


@pytest.mark.asyncio
async def test_pi_mcp_witness_cancellation_prevents_dispatch(
    mcp_witness_installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with (
        mcp_witness(
            mcp_witness_installation, tmp_path, kora_capture, hold_write=True
        ) as run,
        model_peer(responses=mcp_responses()) as model,
    ):
        gate, peer = run.gate, run.peer
        await gate.start(model.origin)
        await gate.key(kora_capture)

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(stopped_mcp_prompt(gate))
            async with asyncio.timeout(5):
                await peer.call_boundary.wait()
            assert peer.initialized
            assert peer.listed
            assert peer.process is not None
            assert peer.process.returncode is None
            gate.stop()
            peer.resume_write()
        peer.assert_reaped()
        assert peer.stdin is not None
        assert peer.stdin.written == [
            "initialize",
            "notifications/initialized",
            "tools/list",
        ]
        assert peer.receipt == b"SX"
        assert not peer.handler_entered.is_set()
        assert not peer.result_observed.is_set()
        assert len(model.requests) == 1
        await gate.release(natural=False)
        gate.assert_reaped()
        run.assert_exact_decision()
        assert_mcp_diagnostics(
            kora_capture, caplog, gate, ("policy.allow_deny.allowed",)
        )


@pytest.mark.asyncio
async def test_pi_mcp_witness_cancellation_joins_original_launch(
    mcp_witness_installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    launch = McpLaunchBarrier()
    async with (
        mcp_witness(
            mcp_witness_installation, tmp_path, kora_capture, launch_barrier=launch
        ) as run,
        model_peer(responses=mcp_responses()) as model,
    ):
        gate, peer = run.gate, run.peer
        await gate.start(model.origin)
        await gate.key(kora_capture)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(stopped_mcp_prompt(gate))
            try:
                async with asyncio.timeout(5):
                    await launch.started.wait()
                    assert launch.process is not None
                    assert launch.process.returncode is None
                    assert launch.exited is not None
                    assert launch.receipts_drained is not None
                    assert peer.process is None
                    assert peer.stdin is not None
                    assert peer.stdin.descriptor is not None

                    gate.stop()

                    assert peer.stdin.descriptor is None
                    with pytest.raises(
                        McpWitnessRefused, match=r"^pi_mcp_witness_refused$"
                    ):
                        await peer.close(gate.clock.monotonic_ns())
                    assert await asyncio.shield(launch.exited) == 0
                    await asyncio.shield(launch.receipts_drained)
                    assert not peer.settled
            finally:
                launch.release.set()
        assert peer.process is launch.process
        peer.assert_reaped()
        assert peer.stdin is not None
        assert peer.stdin.written == []
        assert peer.receipt == b"SX"
        assert not peer.invalid_receipt
        assert not peer.initialized
        assert not peer.result_observed.is_set()
        assert len(model.requests) == 1
        await gate.release(natural=False)
        gate.assert_reaped()
        run.assert_exact_decision()
        assert_mcp_diagnostics(
            kora_capture, caplog, gate, ("policy.allow_deny.allowed",)
        )


@pytest.mark.asyncio
async def test_pi_mcp_witness_lost_result_never_repeats(
    mcp_witness_installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with (
        mcp_witness(mcp_witness_installation, tmp_path, kora_capture, "lost") as run,
        model_peer(responses=mcp_responses()) as model,
    ):
        gate, peer = run.gate, run.peer
        await gate.start(model.origin)
        await gate.key(kora_capture)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(stopped_mcp_prompt(gate))
            async with asyncio.timeout(5):
                await peer.handler_entered.wait()
            assert not peer.result_observed.is_set()
            gate.stop()
        peer.assert_reaped()
        assert peer.stdin is not None
        assert peer.stdin.written.count("tools/call") == 1
        assert peer.receipt in (b"SCE", b"SCEX")
        assert not peer.result_observed.is_set()
        assert len(model.requests) == 1
        await gate.release(natural=False)
        gate.assert_reaped()
        run.assert_exact_decision()
        assert_mcp_diagnostics(
            kora_capture, caplog, gate, ("policy.allow_deny.allowed",)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "premature", [False, True], ids=["mcp-error", "early-terminal"]
)
async def test_pi_mcp_witness_refuses_false_success(
    mcp_witness_installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    caplog: pytest.LogCaptureFixture,
    premature: bool,
) -> None:
    responses = (end_stream(MODEL),) if premature else mcp_responses()
    async with (
        mcp_witness(mcp_witness_installation, tmp_path, kora_capture, "error") as run,
        model_peer(responses=responses) as model,
    ):
        gate, peer = run.gate, run.peer
        await gate.start(model.origin)
        await gate.key(kora_capture)
        with pytest.raises(BridgeRefused, match=r"^pi_bridge_refused$") as refused:
            await gate.prompt(PROMPT)
        assert refused.value.code == "prompt"
        assert len(model.requests) == 1
        assert not peer.result_observed.is_set()
        await gate.release(natural=False)
        gate.assert_reaped()
        if premature:
            assert peer.process is None
            assert peer.receipt == b""
            assert run.decisions == []
        else:
            assert peer.error_result
            assert peer.receipt == b"SCEX"
            assert peer.stdin is not None
            assert peer.stdin.written.count("tools/call") == 1
            peer.assert_reaped()
            run.assert_exact_decision()
        assert_mcp_diagnostics(
            kora_capture,
            caplog,
            gate,
            () if premature else ("policy.allow_deny.allowed",),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["oversized", "malformed"])
async def test_pi_mcp_witness_refuses_invalid_stdio(
    mcp_witness_installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    caplog: pytest.LogCaptureFixture,
    mode: MODE,
) -> None:
    caplog.set_level(logging.DEBUG, logger="mcp")
    async with (
        mcp_witness(mcp_witness_installation, tmp_path, kora_capture, mode) as run,
        model_peer(responses=mcp_responses()) as model,
    ):
        gate, peer = run.gate, run.peer
        await gate.start(model.origin)
        await gate.key(kora_capture)
        with pytest.raises(BridgeRefused, match=r"^pi_bridge_refused$") as refused:
            await gate.prompt(PROMPT)
        assert refused.value.code == "prompt"
        assert gate.clock.monotonic_ns() < gate.cutoff_ns
        assert peer.initialized
        assert peer.invalid_stdio
        assert not peer.listed
        assert not peer.result_observed.is_set()
        assert peer.receipt == b"SX"
        assert len(model.requests) == 1
        peer.assert_reaped()
        await gate.release(natural=False)
        gate.assert_reaped()
        assert_mcp_diagnostics(
            kora_capture, caplog, gate, ("policy.allow_deny.allowed",)
        )


def test_pi_mcp_witness_requires_boolean_in_listed_schema() -> None:
    schema: JsonObject = {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": False,
    }
    frame: JsonObject = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "tools": [
                {
                    "name": MCP_WITNESS_TOOL,
                    "description": DESCRIPTION,
                    "inputSchema": schema,
                }
            ]
        },
    }
    parsed = parse_mcp_response(canonical_bytes(frame) + b"\n", 1, "tools/list")
    assert (
        parsed.message.model_dump(mode="json", by_alias=True, exclude_unset=True)
        == frame
    )
    schema["additionalProperties"] = 0
    with pytest.raises(McpWitnessRefused, match=r"^pi_mcp_witness_refused$"):
        parse_mcp_response(canonical_bytes(frame) + b"\n", 1, "tools/list")


@pytest.mark.asyncio
async def test_pi_mcp_witness_is_excluded_from_ordinary_stage(
    installation: PiInstallation,
    mcp_witness_installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
) -> None:
    clock = SystemClock()
    cutoff = clock.monotonic_ns() + 15 * SECOND
    selected = mcp_witness_installation
    digest = selected.witness_digest
    assert digest is not None
    with pytest.raises(InstallationRefused, match=r"^pi_installation_refused$"):
        verify_pi_installation(selected.root, cutoff, clock)
    ordinary_digest = hashlib.sha256(
        (installation.root / "manifest.json").read_bytes()
    ).hexdigest()
    with pytest.raises(InstallationRefused, match=r"^pi_installation_refused$"):
        verify_mcp_witness_installation(
            installation.root, ordinary_digest, cutoff, clock
        )
    with pytest.raises(InstallationRefused, match=r"^pi_installation_refused$"):
        verify_mcp_witness_installation(selected.root, "0" * 64, cutoff, clock)

    async with (
        model_peer() as model,
        witness(installation, tmp_path / "refused", capture=kora_capture) as gate,
    ):
        await gate.connect()
        reader, writer = gate.streams
        challenge = new_operation_id()
        write_peer(
            writer,
            control_wire(
                "init",
                gate.nonce,
                origin=model.origin,
                model=MODEL,
                profile="mcp-witness",
                cutoff=str((1 << 63) - 1),
            ),
        )
        write_peer(writer, control_wire("activate", gate.nonce, challenge=challenge))
        async with asyncio.timeout(5):
            reply = await reader.readuntil(b"\n")
        assert decode_strict_json(reply, MAX_FRAME_BYTES, 1) == {
            "nonce": gate.nonce,
            "challenge": challenge,
            "kind": "failure",
            "code": "startup",
        }
        assert not model.requests
        assert model.connections == 0
        assert await gate.release(natural=True) == 1
        gate.assert_reaped()
        request = ToolCallRequest(
            "pi",
            MCP_WITNESS_TOOL,
            BASH_CALL_ID,
            None,
            {},
            workspace(gate.checkout.path),
            "graph.node",
        )
        with pytest.raises(KoraProtocolError) as refused:
            await BoundPolicy(AllowDenyPolicy(), context_for(kora_capture)).decide(
                request, layers(), ()
            )
        assert refused.value.code == "policy_harness_unsupported"

    with TemporaryDirectory(dir=tmp_path.resolve()) as directory:
        changed = Path(directory) / "mcp-witness"
        if sys.platform == "darwin":
            subprocess.run(
                ("/bin/cp", "-c", "-R", "-P", selected.root, changed), check=True
            )
        else:
            shutil.copytree(selected.root, changed)
        original = verify_mcp_witness_installation(
            changed, digest, clock.monotonic_ns() + 15 * SECOND, clock
        )
        respond = asyncio.Event()
        async with (
            model_peer(responses=mcp_responses(), response_gate=respond) as model,
            mcp_witness(original, tmp_path / "changed", kora_capture) as run,
        ):
            gate, peer = run.gate, run.peer
            await gate.start(model.origin)
            await gate.key(kora_capture)

            async def refused_mismatch() -> None:
                with pytest.raises(
                    BridgeRefused, match=r"^pi_bridge_refused$"
                ) as failure:
                    await gate.prompt(PROMPT)
                assert failure.value.code == "prompt"

            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(refused_mismatch())
                try:
                    async with asyncio.timeout(5):
                        await model.received.wait()
                    fixed_peer = changed / "installed/fixture/mcp_witness_peer.py"
                    with fixed_peer.open("ab") as stream:
                        stream.write(b"\n")
                finally:
                    respond.set()
            run.assert_exact_decision()
            assert len(model.requests) == 1
            assert peer.process is None
            assert peer.receipt == b""
            assert peer.stdin is not None
            assert peer.stdin.written == []
            assert peer.stdin.descriptor is None
            await gate.release(natural=False)
            gate.assert_reaped()
    assert not changed.exists()
