import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final

from kora.ir.json import JsonObject
from kora.protocols.common import FileStopBinding
from kora.protocols.harness import Enforcement
from kora.protocols.policy import PolicyClient, ToolCallRequest
from kora.protocols.time import Clock
from kora.runner.calls import CallScope, ToolCallLedger, decide_call

MCP_WITNESS_TOOL: Final[str] = "mcp__kora_pi_witness__probe"
POLICY_DENIED: Final[str] = "MCP witness tool denied by policy."
McpWitnessDispatch = Callable[
    [int, Callable[[], bool], FileStopBinding], Awaitable[str]
]


class McpWitnessRefused(ValueError):
    def __init__(self) -> None:
        super().__init__("pi_mcp_witness_refused")


@dataclass(frozen=True)
class McpWitnessRequest:
    id: str
    challenge: str


class PiMcpWitnessCall:
    def __init__(
        self,
        scope: CallScope,
        policy: Callable[[ToolCallRequest], PolicyClient],
        dispatch: McpWitnessDispatch,
        clock: Clock,
    ) -> None:
        if scope.harness != "pi" or scope.output_format:
            raise McpWitnessRefused()
        self._scope = scope
        self._policy = policy
        self._dispatch = dispatch
        self._clock = clock
        self._available = True

    async def run(
        self,
        call: McpWitnessRequest,
        cutoff_ns: int,
        current: Callable[[], bool],
        bind_stop: FileStopBinding,
    ) -> JsonObject:
        if not self._available:
            raise McpWitnessRefused()
        self._available = False
        scope = self._scope
        request = ToolCallRequest(
            harness=scope.harness,
            tool=MCP_WITNESS_TOOL,
            tool_use_id=call.id,
            agent_id=None,
            arguments={},
            workspace=scope.workspace,
            node_path=scope.node_path,
        )
        remaining = cutoff_ns - self._clock.monotonic_ns()
        if remaining <= 0 or not current():
            raise McpWitnessRefused()
        try:
            async with asyncio.timeout(remaining / 1_000_000_000):
                verdict = await decide_call(
                    ToolCallLedger(),
                    Enforcement("continue", None),
                    self._policy(request),
                    request,
                    scope.layers,
                    scope.protected_paths,
                    scope.output_format,
                )
        except TimeoutError:
            raise McpWitnessRefused() from None
        decision = verdict.decision
        if (
            not current()
            or decision is None
            or decision.reason
            in (
                "argument_invalid",
                "request_invalid",
            )
        ):
            raise McpWitnessRefused()
        if not verdict.allow:
            return {"text": POLICY_DENIED, "isError": True}
        text = await self._dispatch(cutoff_ns, current, bind_stop)
        if not current():
            raise McpWitnessRefused()
        return {"text": text, "isError": False}
