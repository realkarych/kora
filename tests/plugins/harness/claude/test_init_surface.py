import asyncio
import json
from pathlib import Path
from tempfile import mkdtemp

import pytest

from kora.conformance.capture import Capture
from kora.conformance.harness import ConformanceSink, Trace
from kora.ir import ErrorClass
from kora.ir.json import JsonObject
from kora.plugins.harness.claude.configuration import (
    CLI_VERSION,
    PUBLISHER_MODEL,
    ClaudeRole,
)
from kora.plugins.harness.claude.trust import (
    REVIEWED_FILE_EDIT_TOOLS,
    REVIEWED_PLUGINS,
    REVIEWED_TOOLS,
    surface_cause,
)
from kora.plugins.policy.allow_deny.patterns import FILE_EDIT_TOOLS
from kora.protocols.policy import PolicyDecision, PolicyLayers, ToolCallRequest
from kora.protocols.time import SystemClock
from tests.plugins.harness.claude import recording_builder as frames
from tests.plugins.harness.claude.conformance_launch import RECORDINGS, ClaudeLaunches
from tests.plugins.harness.claude.test_claude_conformance import make_adapter
from tests.plugins.harness.claude.test_replay_events import (
    claude_capture as claude_capture,
)
from tests.plugins.harness.claude.test_replay_events import context_for
from tests.plugins.harness.claude.test_session_lifecycle import session_spec


class RecordingPolicy:
    def __init__(self) -> None:
        self.requests: list[ToolCallRequest] = []

    async def decide(
        self,
        request: ToolCallRequest,
        layers: PolicyLayers,
        protected_paths: tuple[str, ...],
    ) -> PolicyDecision:
        self.requests.append(request)
        return PolicyDecision(True, "allowed")


class HeldPolicy(RecordingPolicy):
    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def decide(
        self,
        request: ToolCallRequest,
        layers: PolicyLayers,
        protected_paths: tuple[str, ...],
    ) -> PolicyDecision:
        self.entered.set()
        await self.release.wait()
        return await super().decide(request, layers, protected_paths)


def reviewed_plugins() -> list[dict[str, str]]:
    return [{"name": name, "path": "builtin"} for name in sorted(REVIEWED_PLUGINS)]


def reviewed_init() -> dict[str, object]:
    return {
        "claude_code_version": CLI_VERSION,
        "plugins": reviewed_plugins(),
        "tools": list(REVIEWED_TOOLS),
        "mcp_servers": [],
    }


def publisher_init() -> JsonObject:
    return frames.init_frame() | {"model": PUBLISHER_MODEL, "permissionMode": "dontAsk"}


def publisher_recording(path: Path, *messages: JsonObject) -> ClaudeLaunches:
    return ClaudeLaunches(
        Path(mkdtemp(prefix="ki", dir="/tmp")), frames.recording(path, messages)
    )


def decisions(launches: ClaudeLaunches) -> list[object]:
    return [
        json.loads(line)
        for line in launches.recording.with_suffix(".decisions")
        .read_text()
        .splitlines()
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("init_change", "tool", "agent_fields", "expected", "allow"),
    [
        ({}, "Write", {}, "completed", True),
        ({"tools": []}, "Write", {}, "plugin_mismatch", False),
        ({"tools": ["Write", "Edit"]}, "Write", {}, "plugin_mismatch", False),
        ({"tools": ["Write", "Write"]}, "Write", {}, "plugin_mismatch", False),
        (
            {"tools": ["Write", "mcp__local__tool"]},
            "Write",
            {},
            "plugin_mismatch",
            False,
        ),
        ({"model": "claude-sonnet-4-5"}, "Write", {}, "config_check_failed", False),
        (
            {"permissionMode": "acceptEdits"},
            "Write",
            {},
            "config_check_failed",
            False,
        ),
        (
            {"mcp_servers": [{"name": "local", "status": "connected"}]},
            "Write",
            {},
            "config_check_failed",
            False,
        ),
        ({}, "Edit", {}, "policy_error", False),
        ({}, "Write", {"agent_id": "delegated"}, "policy_error", False),
        ({}, "Write", {"agent_id": None}, "policy_error", False),
        ({}, "Write", {"agent_type": "named-agent"}, "policy_error", False),
        (None, "Write", {}, "policy_error", False),
    ],
)
async def test_publisher_checks_exact_init_and_root_write_before_policy(
    tmp_path: Path,
    claude_capture: Capture,
    init_change: JsonObject | None,
    tool: str,
    agent_fields: JsonObject,
    expected: str,
    allow: bool,
) -> None:
    call = frames.hook(tool, "call")
    request = call["request"]
    assert isinstance(request, dict)
    hook_input = request["input"]
    assert isinstance(hook_input, dict)
    hook_input.update(agent_fields)
    prefix = [] if init_change is None else [publisher_init() | init_change]
    launches = publisher_recording(
        tmp_path / "publisher.ndjson",
        *prefix,
        call,
        frames.success(),
    )
    adapter = make_adapter(
        launches.workspace,
        context_for(claude_capture, SystemClock()),
        role=ClaudeRole.LOCAL_GIT_PUBLISHER,
    )
    policy = RecordingPolicy()
    sink = ConformanceSink(None, Trace())

    try:
        async with asyncio.timeout(10):
            result = await adapter.run(session_spec(adapter), policy, sink, launches)

        assert result.stop_reason == expected
        assert len(policy.requests) == int(allow)
        assert decisions(launches) == [
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "allow" if allow else "deny",
                    "permissionDecisionReason": "kora",
                }
            }
        ]
        assert launches.launch is not None
        assert launches.launch.eof
    finally:
        await launches.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prefix", "expected"),
    [
        ([], "config_check_failed"),
        ([{"kora_replay": "await_interrupt"}], "deadline"),
        ([{"tools": ["Write", "Edit"]}], "plugin_mismatch"),
    ],
)
async def test_publisher_checks_init_before_positive_completion(
    tmp_path: Path,
    claude_capture: Capture,
    prefix: list[JsonObject],
    expected: str,
) -> None:
    launches = publisher_recording(
        tmp_path / "publisher.ndjson",
        *(publisher_init() | item if "tools" in item else item for item in prefix),
        frames.success(),
    )
    adapter = make_adapter(
        launches.workspace,
        context_for(claude_capture, SystemClock()),
        role=ClaudeRole.LOCAL_GIT_PUBLISHER,
    )
    policy = RecordingPolicy()
    sink = ConformanceSink(None, Trace())

    try:
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            task = group.create_task(
                adapter.run(session_spec(adapter), policy, sink, launches)
            )
            if expected == "deadline":
                await launches.allocated.wait()
                assert launches.launch is not None
                await launches.launch.waiting.wait()
                sink.stop("deadline")
        result = task.result()

        assert result.stop_reason == expected
        assert result.output is None
        assert not policy.requests
        assert launches.launch is not None
        assert launches.launch.eof
    finally:
        await launches.close()


@pytest.mark.asyncio
async def test_publisher_cannot_allow_write_after_stop_during_policy(
    tmp_path: Path, claude_capture: Capture
) -> None:
    launches = publisher_recording(
        tmp_path / "publisher.ndjson",
        publisher_init(),
        frames.hook("Write", "call"),
        frames.success(),
    )
    adapter = make_adapter(
        launches.workspace,
        context_for(claude_capture, SystemClock()),
        role=ClaudeRole.LOCAL_GIT_PUBLISHER,
    )
    policy = HeldPolicy()
    sink = ConformanceSink(None, Trace())

    try:
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            task = group.create_task(
                adapter.run(session_spec(adapter), policy, sink, launches)
            )
            await policy.entered.wait()
            assert launches.launch is not None
            sink.stop("deadline")
            await launches.launch.interrupted.wait()
            policy.release.set()
        result = task.result()

        assert result.stop_reason == "deadline"
        assert len(policy.requests) == 1
        assert decisions(launches) == [
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": "kora",
                }
            }
        ]
        assert launches.launch.eof
    finally:
        await launches.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value", "cause"),
    [
        (
            "plugins",
            reviewed_plugins() + [{"name": "unreviewed", "path": "builtin"}],
            "plugin_mismatch",
        ),
        ("tools", [*REVIEWED_TOOLS, "MultiEdit"], "plugin_mismatch"),
        ("tools", [*REVIEWED_TOOLS, "StructuredOutput"], "plugin_mismatch"),
        ("claude_code_version", "2.1.300", "version_mismatch"),
        (
            "mcp_servers",
            [{"name": "account", "status": "connected", "source": "claudeai"}],
            "config_check_failed",
        ),
    ],
)
async def test_init_surface_refuses_before_policy(
    tmp_path: Path,
    claude_capture: Capture,
    field: str,
    value: object,
    cause: str,
) -> None:
    lines = (
        (RECORDINGS / "constructed-callback-deny-2.1.301.ndjson")
        .read_text()
        .splitlines()
    )
    init: dict[str, object] = json.loads(lines[0])
    init[field] = value
    lines[0] = json.dumps(init)
    recording = tmp_path / "changed.ndjson"
    recording.write_text("\n".join(lines) + "\n")
    launches = ClaudeLaunches(Path(mkdtemp(prefix="ki", dir="/tmp")), recording)
    adapter = make_adapter(
        launches.workspace, context_for(claude_capture, SystemClock())
    )
    sink = ConformanceSink(None, Trace())
    policy = RecordingPolicy()

    try:
        async with asyncio.timeout(10):
            result = await adapter.run(session_spec(adapter), policy, sink, launches)

        assert result.stop_reason == cause
        assert result.error_class is ErrorClass.CONFIG_ERROR
        assert policy.requests == []
        assert launches.launch is not None
        assert launches.launch.eof
    finally:
        await launches.close()


@pytest.mark.asyncio
async def test_init_surface_accepts_structured_output(claude_capture: Capture) -> None:
    launches = ClaudeLaunches(
        Path(mkdtemp(prefix="ki", dir="/tmp")),
        RECORDINGS / "conformance-structured_output-2.1.301.ndjson",
    )
    adapter = make_adapter(
        launches.workspace, context_for(claude_capture, SystemClock()), True
    )
    policy = RecordingPolicy()
    sink = ConformanceSink(None, Trace())

    try:
        async with asyncio.timeout(10):
            result = await adapter.run(
                session_spec(adapter, config={"output_schema": {"type": "object"}}),
                policy,
                sink,
                launches,
            )

        assert result.error_class is None
        assert result.stop_reason == "completed"
    finally:
        await launches.close()


def test_claude_reviewed_file_edit_tools_match_policy_family() -> None:
    family = set(FILE_EDIT_TOOLS["claude"])

    assert REVIEWED_FILE_EDIT_TOOLS <= REVIEWED_TOOLS
    assert REVIEWED_FILE_EDIT_TOOLS <= family
    assert REVIEWED_TOOLS & family == REVIEWED_FILE_EDIT_TOOLS


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("plugins", reviewed_plugins() * 2),
        ("tools", [*REVIEWED_TOOLS, "Bash"]),
        ("tools", [*REVIEWED_TOOLS, "StructuredOutput", "StructuredOutput"]),
        ("tools", [*REVIEWED_TOOLS, dict[str, object]()]),
        ("plugins", [None]),
        (
            "plugins",
            [
                {"name": name, "path": "/repository/plugins"}
                for name in sorted(REVIEWED_PLUGINS)
            ],
        ),
        ("mcp_servers", [{"source": list[object]()}]),
    ],
)
def test_surface_cause_refuses_duplicates_and_malformed_shapes(
    field: str, value: object
) -> None:
    init = reviewed_init() | {field: value}

    cause = surface_cause(init, output_format=True)

    assert cause == "plugin_mismatch"


@pytest.mark.parametrize("value", [None, [], {"claude_code_version": []}])
def test_surface_cause_is_total_for_non_init(value: object) -> None:
    assert surface_cause(value, output_format=False) == "plugin_mismatch"


def test_surface_cause_accepts_a_model_dependent_tool_subset() -> None:
    offered = [
        name
        for name in REVIEWED_TOOLS
        if name not in {"TaskCreate", "TaskGet", "TaskList", "TaskUpdate"}
    ]

    cause = surface_cause(reviewed_init() | {"tools": offered}, output_format=False)

    assert cause is None
