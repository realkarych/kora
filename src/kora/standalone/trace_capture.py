from kora.plugins.harness.attempt_trace import HarnessTrace
from kora.plugins.harness.trace_capture import TraceObserver, TurnCapture
from kora.plugins.runtime.docker.attempt_trace import AttachedTrace
from kora.protocols.attempt_trace import TRACE_VERSION


def capture_for(
    version: str | None, harness: object, *, team: bool, attached: bool = False
) -> TurnCapture | None:
    if version != TRACE_VERSION or harness not in ("codex", "pi"):
        return None

    def create(thread: str | None, turn: str | None) -> TraceObserver:
        name = "pi" if harness == "pi" else "codex"
        if attached:
            return AttachedTrace(name, thread_id=thread, turn_id=turn)
        return HarnessTrace(name, team=team, thread_id=thread, turn_id=turn)

    capture = TurnCapture(create, attached=attached)
    if harness == "pi":
        capture.bind(None, None)
    return capture
