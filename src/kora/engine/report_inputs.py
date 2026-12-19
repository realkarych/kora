from dataclasses import dataclass
from hashlib import sha256

from kora.engine.attempt_inputs import BoundAttemptInput
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes


@dataclass(frozen=True, slots=True, repr=False)
class ReportInput:
    name: str
    node_path: str
    attempt_id: str
    version_id: str
    summary_digest: str

    def descriptor(self) -> JsonObject:
        return {
            "node_path": self.node_path,
            "agent_attempt_id": self.attempt_id,
            "artifact_version_id": self.version_id,
            "summary_digest": self.summary_digest,
        }


@dataclass(frozen=True, slots=True, repr=False)
class ReportSource:
    run_id: str
    graph_version_id: str
    node_path: str
    inputs: tuple[ReportInput, ...]
    params: JsonObject

    def artifacts(self) -> JsonObject:
        return {
            item.name: BoundAttemptInput(item.name, item.version_id, None).value()
            for item in self.inputs
        }

    def bindings(self) -> JsonObject:
        return {
            "data": {"source": "run_parameter", "run_id": self.run_id, "path": []},
            **self.artifacts(),
        }

    def request(self, attempt_id: str, revision: str) -> bytes:
        common: JsonObject = {
            "run_id": self.run_id,
            "graph_version_id": self.graph_version_id,
            "node_path": self.node_path,
            "attempt_id": attempt_id,
            "script_revision": revision,
            "inputs": self.bindings(),
            "params": self.params,
        }
        if len(self.inputs) == 1:
            item = self.inputs[0]
            return canonical_bytes(
                {
                    **common,
                    "format": "kora.feedback.v1",
                    "agent_attempt_id": item.attempt_id,
                    "summary_digest": item.summary_digest,
                }
            )
        return canonical_bytes(
            {
                **common,
                "format": "kora.feedback.join.v1",
                "producers": {item.name: item.descriptor() for item in self.inputs},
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
