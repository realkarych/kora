import asyncio
from pathlib import Path
from typing import Literal

import pytest

from kora.conformance.capture import Capture
from kora.conformance.common import context_for
from kora.conformance.common import kora_capture as kora_capture
from kora.ir.json import JsonObject
from kora.plugins.harness.pi.file_call import FileOperation, FileRequest, PiFileCalls
from kora.plugins.harness.pi.mcp_witness_call import (
    MCP_WITNESS_TOOL,
    POLICY_DENIED,
    McpWitnessRefused,
    McpWitnessRequest,
    PiMcpWitnessCall,
)
from kora.plugins.harness.pi.shell_call import (
    BashRequest,
    PiShellCall,
    ShellCallRefused,
)
from kora.plugins.policy.allow_deny import AllowDenyPolicy
from kora.protocols.common import (
    FileStopBinding,
    PolicyFileEvidence,
    ProtocolContext,
)
from kora.protocols.errors import KoraProtocolError
from kora.protocols.lifetime import new_operation_id
from kora.protocols.policy import (
    PolicyDecision,
    PolicyFileRefused,
    PolicyFileTool,
    PolicyLayers,
    ToolCallRequest,
)
from kora.protocols.time import SystemClock
from kora.runner.calls import CallScope, PolicyCallFailed, PolicyFailure
from tests.plugins.policy.policy_support import layers, policy, workspace


class _StaticPolicy(AllowDenyPolicy):
    def __init__(
        self,
        decision: PolicyDecision | None = None,
        error: Exception | None = None,
        on_decide: asyncio.Event | None = None,
    ) -> None:
        super().__init__()
        self._decision = decision
        self._error = error
        self._on_decide = on_decide
        self.requests: list[ToolCallRequest] = []

    async def decide(
        self,
        request: ToolCallRequest,
        layers: PolicyLayers,
        protected_paths: tuple[str, ...],
        ctx: ProtocolContext,
    ) -> PolicyDecision:
        self.requests.append(request)
        if self._on_decide is not None:
            self._on_decide.set()
        if self._error is not None:
            raise self._error
        if self._decision is not None:
            return self._decision
        return await super().decide(request, layers, protected_paths, ctx)


class _StaticClient:
    def __init__(
        self,
        decision: PolicyDecision | None = None,
        error: Exception | None = None,
    ) -> None:
        self._decision = decision
        self._error = error

    async def decide(
        self,
        request: ToolCallRequest,
        layers: PolicyLayers,
        protected_paths: tuple[str, ...],
    ) -> PolicyDecision:
        if self._error is not None:
            raise self._error
        assert self._decision is not None
        return self._decision


class _HangingClient:
    async def decide(
        self,
        request: ToolCallRequest,
        layers: PolicyLayers,
        protected_paths: tuple[str, ...],
    ) -> PolicyDecision:
        await asyncio.Event().wait()
        return PolicyDecision(True, "allowed")


class _RecordingObserver:
    def __init__(self, allow: bool) -> None:
        self._allow = allow
        self.calls: list[tuple[FileRequest, str]] = []
        self.results: list[bool] = []

    async def decide(self, call: FileRequest, path: str) -> bool:
        self.calls.append((call, path))
        return self._allow

    async def result(self, *, denied: bool) -> None:
        self.results.append(denied)


@pytest.mark.asyncio
async def test_shell_call_single_use_and_dispatch_without_reporter(
    tmp_path: Path, kora_capture: Capture
) -> None:
    context = context_for(kora_capture)
    dispatched: list[str] = []

    async def dispatch(
        command: str,
        challenge: str,
        cutoff_ns: int,
        current: object,
    ) -> str:
        dispatched.append(command)
        return '{"exit_code":0,"stdout":"ok"}'

    shell = PiShellCall(
        _StaticPolicy(PolicyDecision(True, "allowed")),
        context,
        layers(),
        (),
        workspace(tmp_path),
        "graph.node",
        dispatch,
    )
    request = BashRequest("call-1", new_operation_id(), "printf ok")
    cutoff = context.clock.monotonic_ns() + 1_000_000_000

    first = await shell.run(request, cutoff, lambda: True)
    with pytest.raises(ShellCallRefused, match="pi_shell_refused"):
        await shell.run(request, cutoff, lambda: True)

    assert first == '{"exit_code":0,"stdout":"ok"}'
    assert dispatched == ["printf ok"]


@pytest.mark.asyncio
async def test_shell_call_reporter_mode_returns_denial_json_and_allows_multiple(
    tmp_path: Path, kora_capture: Capture
) -> None:
    context = context_for(kora_capture)
    reports: list[
        tuple[ToolCallRequest, PolicyDecision | None, PolicyFailure | None]
    ] = []
    dispatched: list[str] = []

    async def dispatch(
        command: str,
        challenge: str,
        cutoff_ns: int,
        current: object,
    ) -> str:
        dispatched.append(command)
        return '{"exit_code":0,"stdout":"ran"}'

    denied_shell = PiShellCall(
        _StaticPolicy(PolicyDecision(False, "namespace.deny.0")),
        context,
        layers(),
        (),
        workspace(tmp_path),
        "graph.node",
        dispatch,
        report=lambda req, dec, cause: reports.append((req, dec, cause)),
    )
    invalid_shell = PiShellCall(
        _StaticPolicy(PolicyDecision(False, "argument_invalid")),
        context,
        layers(),
        (),
        workspace(tmp_path),
        "graph.node",
        dispatch,
        report=lambda req, dec, cause: reports.append((req, dec, cause)),
    )
    cutoff = context.clock.monotonic_ns() + 1_000_000_000

    first = await denied_shell.run(
        BashRequest("call-1", new_operation_id(), "touch a"), cutoff, lambda: True
    )
    second = await denied_shell.run(
        BashRequest("call-2", new_operation_id(), "touch b"), cutoff, lambda: True
    )
    with pytest.raises(ShellCallRefused, match="pi_shell_refused"):
        await invalid_shell.run(
            BashRequest("call-3", new_operation_id(), "touch c"), cutoff, lambda: True
        )

    assert first == '{"text":"Shell tool denied by policy.","isError":true}'
    assert second == first
    assert dispatched == []
    assert len(reports) == 3
    assert reports[2][1] == PolicyDecision(False, "argument_invalid")


@pytest.mark.asyncio
async def test_shell_call_refuses_not_current_or_denial_without_reporter(
    tmp_path: Path, kora_capture: Capture
) -> None:
    context = context_for(kora_capture)
    dispatched = 0

    async def dispatch(
        command: str,
        challenge: str,
        cutoff_ns: int,
        current: object,
    ) -> str:
        nonlocal dispatched
        dispatched += 1
        raise AssertionError("dispatch must not run")

    policy_owner = _StaticPolicy(PolicyDecision(False, "namespace.deny.0"))
    denied_shell = PiShellCall(
        policy_owner,
        context,
        layers(),
        (),
        workspace(tmp_path),
        "graph.node",
        dispatch,
    )
    cutoff = context.clock.monotonic_ns() + 1_000_000_000

    with pytest.raises(ShellCallRefused, match="pi_shell_refused"):
        await denied_shell.run(
            BashRequest("call-1", new_operation_id(), "echo no"), cutoff, lambda: False
        )
    with pytest.raises(ShellCallRefused, match="pi_shell_refused"):
        await denied_shell.run(
            BashRequest("call-2", new_operation_id(), "echo no"), cutoff, lambda: True
        )

    assert dispatched == 0
    assert len(policy_owner.requests) == 1


@pytest.mark.asyncio
async def test_file_calls_normalize_sdk_spaces_and_at_prefix(
    tmp_path: Path, kora_capture: Capture
) -> None:
    context = context_for(kora_capture)
    policy_owner = _StaticPolicy()
    staged_paths: list[str] = []

    def stage(tool: PolicyFileTool, path: str, arguments: JsonObject) -> FileOperation:
        staged_paths.append(path)

        async def run(
            evidence: PolicyFileEvidence,
            cutoff_ns: int,
            current: object,
            bind_stop: FileStopBinding | None,
        ) -> str:
            return "content"

        return run

    files = PiFileCalls(
        policy_owner,
        context,
        layers(
            namespace=policy(allow=("Read",)),
            node=policy(allow=("Read",)),
        ),
        (),
        workspace(tmp_path),
        "graph.node",
        stage,
    )
    call = FileRequest("file-1", "read", {"path": "@notes\u00a0file\u202ftwo.txt"})

    result = await files.run(
        call,
        context.clock.monotonic_ns() + 1_000_000_000,
        lambda: True,
        lambda stop: stop,
    )

    assert result == {"text": "content", "isError": False}
    assert staged_paths == ["notes file two.txt"]
    assert policy_owner.requests[0].arguments == {"file_path": "notes file two.txt"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "observer_allow"),
    [("read", False), ("write", True), ("edit", True)],
    ids=["observer-denied", "write-blocked", "edit-blocked"],
)
async def test_file_calls_observer_denies_without_staging(
    tmp_path: Path,
    kora_capture: Capture,
    name: Literal["read", "write", "edit"],
    observer_allow: bool,
) -> None:
    context = context_for(kora_capture)
    observer = _RecordingObserver(allow=observer_allow)

    def stage(tool: PolicyFileTool, path: str, arguments: JsonObject) -> FileOperation:
        raise AssertionError("stage must not run when observer denies")

    files = PiFileCalls(
        _StaticPolicy(PolicyDecision(True, "allowed")),
        context,
        layers(),
        (),
        workspace(tmp_path),
        "graph.node",
        stage,
        observer=observer,
    )

    result = await files.run(
        FileRequest("file-1", name, {"path": "item.txt"}),
        context.clock.monotonic_ns() + 1_000_000_000,
        lambda: True,
        lambda stop: stop,
    )

    assert result == {"text": "File tool denied by policy.", "isError": True}
    assert observer.results == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected_cause"),
    [
        (PolicyCallFailed("timeout"), "policy_timeout"),
        (PolicyCallFailed("error"), "policy_error"),
        (KoraProtocolError("boom", "boom", False, {}), "policy_error"),
    ],
    ids=["timeout", "policy-error", "protocol-error"],
)
async def test_file_calls_report_policy_failures_and_refuse(
    tmp_path: Path,
    kora_capture: Capture,
    error: Exception,
    expected_cause: PolicyFailure,
) -> None:
    context = context_for(kora_capture)
    causes: list[PolicyFailure | None] = []

    def stage(tool: PolicyFileTool, path: str, arguments: JsonObject) -> FileOperation:
        async def run(
            evidence: PolicyFileEvidence,
            cutoff_ns: int,
            current: object,
            bind_stop: FileStopBinding | None,
        ) -> str:
            raise AssertionError("dispatch must not run")

        return run

    files = PiFileCalls(
        _StaticPolicy(error=error),
        context,
        layers(),
        (),
        workspace(tmp_path),
        "graph.node",
        stage,
        report=lambda req, dec, cause: causes.append(cause),
    )

    with pytest.raises(PolicyFileRefused):
        await files.run(
            FileRequest("file-1", "read", {"path": "item.txt"}),
            context.clock.monotonic_ns() + 1_000_000_000,
            lambda: True,
            lambda stop: stop,
        )

    assert causes == [expected_cause]


@pytest.mark.asyncio
async def test_file_calls_reject_non_string_path_invalid_reason_and_oversized_result(
    tmp_path: Path, kora_capture: Capture
) -> None:
    context = context_for(kora_capture)
    staged_paths: list[str] = []
    dispatched = 0

    def oversized_stage(
        tool: PolicyFileTool, path: str, arguments: JsonObject
    ) -> FileOperation:
        staged_paths.append(path)

        async def run(
            evidence: PolicyFileEvidence,
            cutoff_ns: int,
            current: object,
            bind_stop: FileStopBinding | None,
        ) -> str:
            nonlocal dispatched
            dispatched += 1
            return "x" * 8193

        return run

    invalid_files = PiFileCalls(
        _StaticPolicy(PolicyDecision(False, "argument_invalid")),
        context,
        layers(),
        (),
        workspace(tmp_path),
        "graph.node",
        oversized_stage,
    )
    oversized_files = PiFileCalls(
        _StaticPolicy(),
        context,
        layers(
            namespace=policy(allow=("Read",)),
            node=policy(allow=("Read",)),
        ),
        (),
        workspace(tmp_path),
        "graph.node",
        oversized_stage,
    )
    cutoff = context.clock.monotonic_ns() + 1_000_000_000

    with pytest.raises(PolicyFileRefused, match="pi_file_refused"):
        await oversized_files.run(
            FileRequest("file-0", "read", {"path": 123}),
            cutoff,
            lambda: True,
            lambda stop: stop,
        )
    with pytest.raises(PolicyFileRefused, match="pi_file_refused"):
        await invalid_files.run(
            FileRequest("file-1", "read", {"path": "item.txt"}),
            cutoff,
            lambda: True,
            lambda stop: stop,
        )
    with pytest.raises(PolicyFileRefused, match="pi_file_refused"):
        await oversized_files.run(
            FileRequest("file-2", "read", {"path": "item.txt"}),
            cutoff,
            lambda: True,
            lambda stop: stop,
        )

    assert staged_paths == ["item.txt", "item.txt"]
    assert dispatched == 1


def test_mcp_witness_init_refuses_wrong_harness_or_output_format(
    tmp_path: Path,
) -> None:
    clock = SystemClock()
    wrong_harness = CallScope(
        "claude", workspace(tmp_path), "graph.node", layers(), (), False
    )
    with_format = CallScope("pi", workspace(tmp_path), "graph.node", layers(), (), True)

    async def dispatch(
        cutoff_ns: int, current: object, bind_stop: FileStopBinding
    ) -> str:
        return "probe"

    with pytest.raises(McpWitnessRefused, match="pi_mcp_witness_refused"):
        PiMcpWitnessCall(
            wrong_harness,
            lambda _req: _StaticClient(PolicyDecision(True, "allowed")),
            dispatch,
            clock,
        )
    with pytest.raises(McpWitnessRefused, match="pi_mcp_witness_refused"):
        PiMcpWitnessCall(
            with_format,
            lambda _req: _StaticClient(PolicyDecision(True, "allowed")),
            dispatch,
            clock,
        )


@pytest.mark.asyncio
async def test_mcp_witness_allow_single_use_deny_and_timeout(
    tmp_path: Path,
) -> None:
    clock = SystemClock()
    scope = CallScope("pi", workspace(tmp_path), "graph.node", layers(), (), False)
    dispatched = 0

    async def dispatch(
        cutoff_ns: int, current: object, bind_stop: FileStopBinding
    ) -> str:
        nonlocal dispatched
        dispatched += 1
        return "witness-ok"

    allowed = PiMcpWitnessCall(
        scope,
        lambda _req: _StaticClient(PolicyDecision(True, "allowed")),
        dispatch,
        clock,
    )
    denied = PiMcpWitnessCall(
        scope,
        lambda _req: _StaticClient(PolicyDecision(False, "namespace.deny.0")),
        dispatch,
        clock,
    )
    expired = PiMcpWitnessCall(
        scope,
        lambda _req: _StaticClient(PolicyDecision(True, "allowed")),
        dispatch,
        clock,
    )
    timed_out = PiMcpWitnessCall(
        scope,
        lambda _req: _HangingClient(),
        dispatch,
        clock,
    )
    request = McpWitnessRequest("mcp-1", new_operation_id())
    cutoff = clock.monotonic_ns() + 1_000_000_000

    allow_result = await allowed.run(request, cutoff, lambda: True, lambda stop: stop)
    deny_result = await denied.run(request, cutoff, lambda: True, lambda stop: stop)
    with pytest.raises(McpWitnessRefused):
        await allowed.run(request, cutoff, lambda: True, lambda stop: stop)
    with pytest.raises(McpWitnessRefused):
        await expired.run(
            request, clock.monotonic_ns() - 1, lambda: True, lambda stop: stop
        )
    with pytest.raises(McpWitnessRefused):
        await timed_out.run(
            request,
            clock.monotonic_ns() + 20_000_000,
            lambda: True,
            lambda stop: stop,
        )

    assert MCP_WITNESS_TOOL == "mcp__kora_pi_witness__probe"
    assert allow_result == {"text": "witness-ok", "isError": False}
    assert deny_result == {"text": POLICY_DENIED, "isError": True}
    assert dispatched == 1
