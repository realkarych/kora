from dataclasses import dataclass
from hashlib import sha256

from kora.engine.report_inputs import SummarySource
from kora.engine.run_input_values import RunInputValueRejected, decode_run_input_value
from kora.ir.command_result import CommandResult
from kora.ir.feedback import feedback_config
from kora.ir.json import JsonObject, parse_json_object
from kora.ir.parameter_issue import ParameterIssue, ParameterRule
from kora.ir.personal_dag import builtin_operation
from kora.ir.structured_output import (
    parse_structured_output,
    parse_structured_output_json,
    same_descriptor,
)
from kora.ir.transforms import InvalidTransform, transform
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.first_agent import FirstAgentInstallation, check_personal_grant
from kora.models.worker_claims import WorkerClaim
from kora.protocols.first_agent import FirstAgentMismatch
from kora.standalone.feedback_report import (
    FeedbackInvalid,
    candidate_ids,
    checked_report,
    validate_data,
)
from kora.standalone.report_process import report_revision


def selection_parameter_issue(payload: bytes) -> ParameterIssue | None:
    try:
        candidate_ids(decode_run_input_value(payload, max_bytes=65536))
    except FeedbackInvalid as failure:
        return ParameterIssue(
            failure.field_path, ParameterRule(failure.rule), failure.expected
        )
    except RunInputValueRejected:
        return ParameterIssue("params", ParameterRule.SCHEMA)
    return None


def report_parameter_issue(payload: bytes) -> ParameterIssue | None:
    try:
        validate_data(decode_run_input_value(payload, max_bytes=65536))
    except FeedbackInvalid as failure:
        return ParameterIssue(
            failure.field_path, ParameterRule(failure.rule), failure.expected
        )
    except RunInputValueRejected:
        return ParameterIssue("params", ParameterRule.SCHEMA)
    return None


@dataclass(frozen=True, slots=True, repr=False)
class UnavailableReport:
    attempt_id: str

    def sealed(self, claim: WorkerClaim, installation: FirstAgentInstallation) -> bytes:
        check_personal_grant(claim, installation, "command")
        if not same_descriptor(dict(claim.resolved_config), feedback_config()):
            builtin_operation(dict(claim.resolved_config))
        if claim.attempt_id != self.attempt_id:
            raise FirstAgentMismatch()
        return canonical_bytes(
            {
                "format": "kora.feedback.unavailable.v1",
                "run_id": claim.run_id,
                "attempt_id": claim.attempt_id,
                "graph_version_id": claim.execution_context.graph_version_id,
                "node_path": claim.node_path,
                "inputs": dict(claim.input_bindings),
            }
        )


@dataclass(frozen=True, slots=True, repr=False)
class ReportRequest:
    source: SummarySource
    summaries: dict[str, JsonObject]

    @property
    def builtin(self) -> bool:
        return (
            self.source.config is not None and self.source.config != feedback_config()
        )

    @property
    def revision(self) -> str:
        return report_revision(builtin=self.builtin)

    def sealed(self, claim: WorkerClaim, installation: FirstAgentInstallation) -> bytes:
        check_personal_grant(claim, installation, "command")
        source = self.source
        if (
            source.run_id != claim.run_id
            or source.node_path != claim.node_path
            or source.graph_version_id != claim.execution_context.graph_version_id
            or source.bindings() != claim.input_bindings
            or canonical_bytes(source.params) != canonical_bytes(claim.params)
            or not same_descriptor(
                dict(claim.resolved_config), source.config or feedback_config()
            )
            or claim.execution_policy.get("values")
            != {"namespace": {}, "node": {"tool_policy": {}}}
            or claim.execution_policy.get("semantics")
            != claim.execution_context.execution_semantics
            or self.summaries.keys() != {item.name for item in source.inputs}
            or any(
                sha256(
                    parse_structured_output(self.summaries[item.name]).canonical_bytes()
                ).hexdigest()
                != item.summary_digest
                for item in source.inputs
            )
        ):
            raise FirstAgentMismatch()
        return source.report_request(claim.attempt_id, self.revision)

    def document(self) -> JsonObject:
        inputs = self.source.resolve(self.summaries)
        if self.builtin and self.source.config is not None:
            op, ports, spec = builtin_operation(self.source.config)
            return {"op": op, "ports": list(ports), "spec": spec, "inputs": inputs}
        return inputs

    def stdin(self) -> bytes:
        return canonical_bytes(self.document())

    def verify(self, value: JsonObject) -> None:
        if self.builtin and self.source.config is not None:
            op, ports, spec = builtin_operation(self.source.config)
            try:
                expected = transform(
                    op, spec, ports, self.source.resolve(self.summaries)
                )
            except InvalidTransform:
                raise FeedbackInvalid() from None
            if not same_descriptor(value, expected):
                raise FeedbackInvalid()
            return
        expected = parse_json_object(
            checked_report(dict(self.document())), max_bytes=1024 * 1024
        )
        if not same_descriptor(value, expected):
            raise FeedbackInvalid()


def command_receipt(revision: str, duration_ms: int) -> JsonObject:
    digest = "sha256:" + sha256(b"").hexdigest()
    stream: JsonObject = {
        "storage_ref": digest,
        "payload_digest": digest,
        "size": 0,
        "observed_bytes": 0,
        "eof": True,
        "truncated": False,
        "tail_base64": "",
    }
    return CommandResult(
        {
            "exit_code": 0,
            "signal": None,
            "termination": "none",
            "stop_reason": "completed",
            "duration_ms": duration_ms,
            "repo": "local",
            "commit": revision,
            "base_commit": revision,
            "protected_paths": [],
            "protection": "unprotected",
            "resources": [],
            "resource_set_digest": None,
            "resource_protection": "none",
            "stdout": stream,
            "stderr": dict(stream),
        }
    ).value


@dataclass(frozen=True, slots=True, repr=False)
class ReportResult:
    payload: bytes
    duration_ms: int

    def checked(self, request: ReportRequest) -> tuple[JsonObject, JsonObject]:
        value = parse_json_object(
            parse_structured_output_json(self.payload).value, max_bytes=1024 * 1024
        )
        request.verify(value)
        return value, command_receipt(request.revision, self.duration_ms)
