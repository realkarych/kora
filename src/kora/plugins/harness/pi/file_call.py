from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final, Protocol

from kora.ir.json import JsonObject
from kora.plugins.harness.pi.shell_call import DecisionObserver
from kora.protocols.common import FileStopBinding, PolicyFileEvidence, ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.policy import (
    Policy,
    PolicyFileRefused,
    PolicyFileTool,
    PolicyLayers,
    ToolCallRequest,
)
from kora.protocols.vcs import WorkspaceRef
from kora.runner.agent import BoundPolicy
from kora.runner.calls import PolicyCallFailed

FileOperation = Callable[
    [PolicyFileEvidence, int, Callable[[], bool], FileStopBinding | None],
    Awaitable[str],
]
FileStage = Callable[[PolicyFileTool, str, JsonObject], FileOperation]
_SDK_SPACES: Final = dict.fromkeys(
    map(
        ord,
        "\u00a0\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u205f\u3000",
    ),
    " ",
)
_RESULT_BYTES: Final[int] = 8192


@dataclass(frozen=True, repr=False, slots=True)
class FileRequest:
    id: str
    name: PolicyFileTool
    action: JsonObject
    turn: str | None = None


class PiFileObserver(Protocol):
    async def decide(self, call: FileRequest, path: str) -> bool: ...

    async def result(self, *, denied: bool) -> None: ...


class PiFileCalls:
    def __init__(
        self,
        policy: Policy,
        context: ProtocolContext,
        layers: PolicyLayers,
        protected: tuple[str, ...],
        workspace: WorkspaceRef,
        node_path: str,
        stage: FileStage,
        observer: PiFileObserver | None = None,
        report: DecisionObserver | None = None,
    ) -> None:
        self._policy = BoundPolicy(policy, context)
        self._layers = layers
        self._protected = protected
        self._workspace = workspace
        self._node = node_path
        self._stage = stage
        self.observer = observer
        self._report = report

    async def run(
        self,
        call: FileRequest,
        cutoff_ns: int,
        current: Callable[[], bool],
        bind_stop: FileStopBinding,
    ) -> JsonObject:
        path = call.action.get("path")
        if not current() or not isinstance(path, str):
            raise PolicyFileRefused()
        lexical = path.translate(_SDK_SPACES).removeprefix("@")
        request = ToolCallRequest(
            harness="pi",
            tool=call.name.capitalize(),
            tool_use_id=call.id,
            agent_id=None,
            arguments={"file_path": lexical},
            workspace=self._workspace,
            node_path=self._node,
        )
        observer = self.observer
        if observer is not None and (
            not await observer.decide(call, lexical) or call.name != "read"
        ):
            if not current():
                raise PolicyFileRefused()
            await observer.result(denied=True)
            return {"text": "File tool denied by policy.", "isError": True}
        dispatch = self._stage(call.name, lexical, call.action)
        if not current():
            raise PolicyFileRefused()
        try:
            decision, evidence = await self._policy.decide_file(
                request, self._layers, self._protected
            )
        except (KoraProtocolError, PolicyCallFailed) as error:
            if self._report is not None:
                timeout = (
                    isinstance(error, PolicyCallFailed) and error.kind == "timeout"
                )
                self._report(
                    request, None, "policy_timeout" if timeout else "policy_error"
                )
            raise PolicyFileRefused() from None
        if self._report is not None:
            self._report(request, decision, None)
        if not current() or decision.reason in ("argument_invalid", "request_invalid"):
            raise PolicyFileRefused()
        if evidence is None:
            if observer is not None:
                await observer.result(denied=True)
            return {"text": "File tool denied by policy.", "isError": True}
        text = await dispatch(evidence, cutoff_ns, current, bind_stop)
        if not current() or len(text.encode()) > _RESULT_BYTES:
            raise PolicyFileRefused()
        if observer is not None:
            await observer.result(denied=False)
        return {"text": text, "isError": False}
