import asyncio
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import mkdtemp

from kora.conformance.capture import captured
from kora.conformance.common import utc_now
from kora.conformance.harness import ConformancePolicy, ConformanceSink, Trace
from kora.ir import ToolPolicy
from kora.observability import LoggingSettings
from kora.plugins.harness.claude.configuration import ClaudeRole
from kora.plugins.harness.claude.session import COMPONENT
from kora.plugins.policy.allow_deny import AllowDenyPolicy
from kora.protocols.common import ProtocolContext
from kora.protocols.policy import (
    PolicyClient,
    PolicyDecision,
    PolicyLayers,
    ToolCallRequest,
)
from kora.protocols.time import Clock, SystemClock
from tests.plugins.harness.claude.contained import (
    network_counters,
    probe_outbound,
    released,
)
from tests.plugins.harness.claude.scripted_launch import ScriptedLaunches
from tests.plugins.harness.claude.scripted_model import (
    ScriptedState,
    mapping,
    objects,
    publisher_content,
    publisher_message,
    serve,
    stop_server,
    tool_results,
)
from tests.plugins.harness.claude.test_claude_conformance import make_adapter
from tests.plugins.harness.claude.test_replay_events import context_for
from tests.plugins.harness.claude.test_session_lifecycle import session_spec


def scripted_calls(value: object) -> list[tuple[str, dict[str, object]]]:
    calls: list[tuple[str, dict[str, object]]] = []
    entries = objects(value)
    assert entries is not None
    for item in entries:
        pair = objects(item)
        assert pair is not None
        assert len(pair) == 2
        name, arguments = pair
        assert isinstance(name, str)
        payload = mapping(arguments)
        assert payload is not None
        calls.append((name, payload))
    return calls


@dataclass
class AllowDenyClient:
    ctx: ProtocolContext
    provider: AllowDenyPolicy = field(default_factory=AllowDenyPolicy)
    decisions: list[dict[str, object]] = field(default_factory=lambda: [])

    async def decide(
        self,
        request: ToolCallRequest,
        layers: PolicyLayers,
        protected_paths: tuple[str, ...],
    ) -> PolicyDecision:
        decision = await self.provider.decide(
            request, layers, protected_paths, self.ctx
        )
        self.decisions.append(
            {
                "tool_use_id": request.tool_use_id,
                "tool": request.tool,
                "subagent": request.agent_id is not None,
                "allow": decision.allow,
                "reason": decision.reason,
            }
        )
        return decision


class RaisingPolicy:
    async def decide(
        self,
        request: ToolCallRequest,
        layers: PolicyLayers,
        protected_paths: tuple[str, ...],
    ) -> PolicyDecision:
        raise RuntimeError("kora-decision-failure-1646")


async def cancel_when_started(
    marker: Path, sink: ConformanceSink, clock: Clock
) -> None:
    deadline = clock.monotonic_ns() + 30_000_000_000
    while not marker.is_file():
        if clock.monotonic_ns() >= deadline:
            raise AssertionError("the tool child did not start")
        await clock.sleep_until(min(deadline, clock.monotonic_ns() + 50_000_000))
    sink.stop("cancel")


def open_descriptors() -> dict[int, tuple[int, int, int]]:
    descriptors: dict[int, tuple[int, int, int]] = {}
    for name in os.listdir("/proc/self/fd"):
        descriptor = int(name)
        try:
            entry = os.fstat(descriptor)
        except OSError:
            continue
        descriptors[descriptor] = entry.st_dev, entry.st_ino, entry.st_mode
    return descriptors


async def scenario(config: dict[str, object]) -> dict[str, object]:
    workspace = config["workspace"]
    markers = config["markers"]
    assert isinstance(workspace, str)
    assert isinstance(markers, str)
    contained = config.get("contained", False)
    denied_tool = config.get("denied_tool", "Forbidden")
    policy_name = config.get("policy", "conformance")
    cancel_marker = config.get("cancel_marker")
    publisher = config.get("publisher") is True
    assert isinstance(contained, bool)
    assert isinstance(denied_tool, str)
    assert policy_name in ("conformance", "raising", "allow_deny")
    assert cancel_marker is None or isinstance(cancel_marker, str)
    before = network_counters() if contained else None
    permission_mode = config.get("permission_mode", "dont_ask")
    assert isinstance(permission_mode, str)
    layer_config = mapping(config.get("layers", {}))
    assert layer_config is not None
    layers = PolicyLayers(
        ToolPolicy.model_validate(layer_config.get("namespace", {})),
        ToolPolicy.model_validate(layer_config.get("node", {})),
    )
    paths = objects(config.get("protected_paths", []))
    assert paths is not None
    protected_paths: list[str] = []
    for path in paths:
        assert isinstance(path, str)
        protected_paths.append(path)
    state = ScriptedState(
        scripted_calls(config["calls"]),
        scripted_calls(config.get("subagent_calls", [])),
    )
    server, thread, base_url = serve(state)
    launches = ScriptedLaunches(
        Path(mkdtemp(prefix="ki", dir="/tmp")), Path(workspace), base_url
    )
    if publisher:
        assert contained
        state.observe_cli = launches.observe_original_cli
    stderr = os.fstat(2)
    try:
        with captured(COMPONENT, LoggingSettings(), "isolation", utc_now) as capture:
            baseline_descriptors = open_descriptors() if publisher else {}
            baseline_tasks = asyncio.all_tasks()
            clock = SystemClock()
            ctx = context_for(capture, clock)
            adapter = make_adapter(
                Path(workspace),
                ctx,
                layers=layers,
                protected_paths=tuple(protected_paths),
                role=ClaudeRole.LOCAL_GIT_PUBLISHER
                if publisher
                else ClaudeRole.STANDARD,
            )
            sink = ConformanceSink(None, Trace())
            recording = AllowDenyClient(ctx)
            policy: PolicyClient = (
                recording
                if policy_name == "allow_deny"
                else RaisingPolicy()
                if policy_name == "raising"
                else ConformancePolicy(denied_tool, sink.trace)
            )

            async with asyncio.timeout(60):
                watcher = (
                    asyncio.create_task(
                        cancel_when_started(Path(cancel_marker), sink, clock)
                    )
                    if cancel_marker is not None
                    else None
                )
                try:
                    result = await adapter.run(
                        session_spec(
                            adapter, config={"permission_mode": permission_mode}
                        ),
                        policy,
                        sink,
                        launches,
                    )
                    if watcher is not None:
                        await watcher
                finally:
                    if watcher is not None and not watcher.done():
                        watcher.cancel()
                        await asyncio.gather(watcher, return_exceptions=True)

            first_offer: dict[str, object] | None = None
            publisher_requests = 0
            publisher_results: list[dict[str, object]] = []
            offered_calls = {
                f"toolu_scripted_{index}": name
                for index, (name, _) in enumerate(state.calls)
            }
            if publisher:
                with state.lock:
                    original_cli = state.original_cli
                assert original_cli is not None
                launches.require_original_reap(original_cli)
                assert not await released(
                    workspace, clock, clock.monotonic_ns() + 5_000_000_000
                )
                server.wait_for_request_closure()
                assert asyncio.all_tasks() == baseline_tasks
                assert open_descriptors() == baseline_descriptors
                with state.lock:
                    offered_messages = tuple(state.messages_bodies)
                    paths = tuple(state.paths)
                assert offered_messages
                assert all(
                    path.partition("?")[0]
                    in ("/v1/messages", "/v1/messages/count_tokens")
                    for path in paths
                )
                for index, raw in enumerate(offered_messages):
                    assert raw is not None
                    body = mapping(json.loads(raw))
                    assert body is not None
                    publisher_message(body, offered_calls)
                    publisher_results.extend(tool_results(body))
                    if index == 0:
                        first_offer = {
                            "model": body["model"],
                            "tools": body["tools"],
                            "mcp_servers": body.get("mcp_servers"),
                        }
                publisher_requests = len(offered_messages)

            frames = [
                mapping(json.loads(line))
                for line in launches.stream.read_text().splitlines()
            ]
            init = next(
                frame
                for frame in frames
                if frame is not None and frame.get("subtype") == "init"
            )
            if publisher:
                for frame in frames:
                    assert frame is not None
                    if frame.get("type") in ("assistant", "user"):
                        message = mapping(frame.get("message"))
                        assert message is not None
                        publisher_content(message.get("content"), offered_calls)
                    if frame.get("type") == "stream_event":
                        event = mapping(frame.get("event"))
                        assert event is not None
                        if event.get("type") == "content_block_start":
                            publisher_content(
                                [event.get("content_block")], offered_calls
                            )
            config_settings = launches.placements["harness_config"] / "settings.json"
            report: dict[str, object] = {
                "decisions": recording.decisions,
                "config_settings": config_settings.read_text()
                if config_settings.exists()
                else None,
                "cause": result.stop_reason,
                "diagnostics": capture.finish(),
                "error_class": result.error_class,
                "policy_bypass": result.policy_bypass,
                "denials": result.denials.model_dump(mode="json"),
                "init": {
                    key: init.get(key)
                    for key in (
                        "plugins",
                        "tools",
                        "mcp_servers",
                        "model",
                        "permissionMode",
                        "skills",
                        "agents",
                        "slash_commands",
                    )
                },
                "recorder": launches.recorder_report(),
                "starts": len(launches.starts.read_text().splitlines()),
                "probes": len(launches.probes.read_text().splitlines())
                if launches.probes.exists()
                else 0,
                "events": [event.model_dump(mode="json") for event in sink.events],
                "placements": {
                    name: str(path) for name, path in launches.placements.items()
                },
                "base_url": base_url,
                "child_stderr": [stderr.st_dev, stderr.st_ino],
                "markers": [str(path) for path in Path(markers).iterdir()],
                "control_socket": str(launches.root / "s"),
                "report_path": str(launches.report_path),
            }
            if first_offer is not None:
                with state.lock:
                    tool_responses = list(state.tool_responses)
                report.update(
                    first_offer=first_offer,
                    original_resources_closed=True,
                    publisher_requests=publisher_requests,
                    publisher_results=publisher_results,
                    tool_responses=tool_responses,
                )
    finally:
        try:
            await launches.close()
        finally:
            stop_server(server, thread)
    bodies, clients, unauthorized = state.observed_requests()
    report.update(requests=bodies, clients=clients, unauthorized_requests=unauthorized)
    with state.lock:
        report["server_tool_requests"] = list(state.server_tool_requests)
    report["leftover"] = await released(
        workspace, clock, clock.monotonic_ns() + 5_000_000_000
    )
    if contained:
        after = network_counters()
        probe_outbound()
        report["network"] = {
            "before": before,
            "after": after,
            "probed": network_counters(),
        }
    else:
        report["network"] = None
    return report


if __name__ == "__main__":
    configuration = mapping(json.loads(Path(sys.argv[1]).read_text()))
    assert configuration is not None
    report = configuration["report"]
    assert isinstance(report, str)
    Path(report).write_text(json.dumps(asyncio.run(scenario(configuration))))
