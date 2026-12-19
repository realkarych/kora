from dataclasses import dataclass
from hashlib import sha256

from kora.engine.attempt_inputs import BoundAttemptInput
from kora.ir.feedback import ReportMode
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes


@dataclass(frozen=True, slots=True, repr=False)
class ReportSource:
    run_id: str
    graph_version_id: str
    node_path: str
    agent_attempt: str
    version_id: str
    summary_digest: str
    params: JsonObject
    mode: ReportMode = ReportMode.RANK

    def bindings(self) -> JsonObject:
        return {
            "data": {"source": "run_parameter", "run_id": self.run_id, "path": []},
            self.mode.value: BoundAttemptInput(
                self.mode.value, self.version_id, None
            ).value(),
        }

    def request(self, attempt_id: str, revision: str) -> bytes:
        return canonical_bytes(
            {
                "format": "kora.feedback.v1",
                "run_id": self.run_id,
                "graph_version_id": self.graph_version_id,
                "node_path": self.node_path,
                "attempt_id": attempt_id,
                "script_revision": revision,
                "agent_attempt_id": self.agent_attempt,
                "summary_digest": self.summary_digest,
                "inputs": self.bindings(),
                "params": self.params,
            }
        )


def report_digest(request_digest: str, output_digest: str, result_digest: str) -> str:
    return sha256(
        canonical_bytes(
            {
                "request": request_digest,
                "report": output_digest,
                "result": result_digest,
            }
        )
    ).hexdigest()
