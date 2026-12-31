from dataclasses import dataclass, field
from hashlib import sha256

from kora.engine.attempt_inputs import BoundAttemptInput
from kora.ir.feedback import FeedbackTopics
from kora.ir.json import JsonObject, JsonValue
from kora.ir.transforms import InvalidTransform, project
from kora.ir.validation_diagnosis import ValidationDiagnosis, pointer_child
from kora.ir.vcs_ref_json import canonical_bytes
from kora.protocols.first_agent import SummaryReference


class MissingSelection(InvalidTransform):
    def __init__(self, port: str) -> None:
        self.diagnosis = ValidationDiagnosis(
            stage="input_selection",
            rule="missing_input",
            instance_path=pointer_child("", port),
        )
        super().__init__("missing_field")


def _select(value: JsonValue, path: str, port: str) -> JsonValue:
    try:
        return project(value, path)
    except InvalidTransform as error:
        if error.args == ("missing_field",):
            raise MissingSelection(port) from None
        raise


@dataclass(frozen=True, slots=True, repr=False)
class BranchValue:
    producer: str
    version_id: str
    attempt_id: str
    storage_ref: str
    size: int
    digest: str
    payload: bytes


@dataclass(frozen=True, slots=True, repr=False)
class SummarySource:
    run_id: str
    graph_version_id: str
    node_path: str
    inputs: tuple[SummaryReference, ...]
    params: JsonObject
    bound: JsonObject | None = None
    config: JsonObject | None = None
    branch_values: tuple[BranchValue, ...] = field(default=(), compare=False)
    branch_pending: frozenset[str] = field(default=frozenset(), compare=False)
    topics: FeedbackTopics | None = None
    resolved_rev: str | None = None
    patch_sha256: str | None = None
    change_ref: str | None = None
    verification_inputs: tuple[str, ...] = ()

    def resolve(self, summaries: dict[str, JsonObject]) -> JsonObject:
        if self.bound is None:
            return {"data": self.params, **summaries}
        result: JsonObject = {}
        for name, entry in self.bound.items():
            if not isinstance(entry, dict):
                raise InvalidTransform("invalid_binding")
            source = entry.get("source")
            path = entry.get("path")
            if source == "run_parameter" and isinstance(path, list):
                value: JsonValue = self.params
                for key in path:
                    if not isinstance(key, str):
                        raise InvalidTransform("invalid_path")
                    value = _select(value, key, name)
                result[name] = value
            elif source == {"kind": "absent"}:
                continue
            elif name in summaries:
                result[name] = (
                    _select(summaries[name], path, name)
                    if isinstance(path, str)
                    else summaries[name]
                )
            else:
                raise InvalidTransform("missing_input")
        return result

    def descriptors(self) -> list[JsonValue]:
        return [
            {
                "name": name,
                "binding": value,
                "producer": next(
                    (item.descriptor() for item in self.inputs if item.name == name),
                    None,
                ),
            }
            for name, value in sorted(self.bindings().items())
        ]

    def artifacts(self) -> JsonObject:
        return {
            item.name: BoundAttemptInput(item.name, item.version_id, None).value()
            for item in self.inputs
        }

    def bindings(self) -> JsonObject:
        if self.bound is not None:
            return self.bound
        return {
            "data": {"source": "run_parameter", "run_id": self.run_id, "path": []},
            **self.artifacts(),
        }

    def report_request(self, attempt_id: str, revision: str) -> bytes:
        common: JsonObject = {
            "run_id": self.run_id,
            "graph_version_id": self.graph_version_id,
            "node_path": self.node_path,
            "attempt_id": attempt_id,
            "script_revision": revision,
            "inputs": self.bindings(),
            "params": self.params,
        }
        if self.config is not None and "timeout_seconds" in self.config:
            common["rendered"] = {
                "workspace_revision": self.resolved_rev,
                "patch_sha256": self.patch_sha256,
            }
        if self.bound is not None:
            return canonical_bytes(
                {
                    **common,
                    "format": "kora.builtin.v1",
                    "config": self.config,
                    "producers": self.descriptors(),
                }
            )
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
