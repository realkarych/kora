from dataclasses import dataclass
from hashlib import sha256

from kora.engine.report_inputs import SummarySource
from kora.engine.run_input_values import RunInputValueRejected, decode_run_input_value
from kora.ir.agent_workspace import CommandProfile, pinned_workspace, trusted_command
from kora.ir.command_result import command_receipt as command_receipt
from kora.ir.feedback import feedback_config
from kora.ir.json import JsonObject, parse_json_object
from kora.ir.parameter_issue import ParameterIssue, ParameterRule
from kora.ir.personal_dag import builtin_operation, personal_extension
from kora.ir.personal_extensions import (
    Discovery,
    Module,
    PersonalExtension,
    valid_extension_output,
)
from kora.ir.structured_output import (
    parse_structured_output,
    parse_structured_output_json,
    same_descriptor,
)
from kora.ir.transforms import InvalidTransform, transform
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.first_agent import (
    FirstAgentInstallation,
    check_personal_grant,
    workspace_change,
)
from kora.models.worker_claims import WorkerClaim
from kora.protocols.first_agent import FirstAgentMismatch
from kora.standalone.feedback_report import (
    FeedbackInvalid,
    candidate_ids,
    validate_data,
    worker_report,
)
from kora.standalone.report_process import LEGACY_FEEDBACK_REVISION, report_revision

MAPPED_BUILTIN_REVISION = (
    "183abbbbb7733355014dc5c33d4932e4bcd47b25c7f3fa6099047b018fce5414"
)
PRIOR_BUILTIN_REVISION = (
    "4f0d9a9caf79c22851b76843ed8f6e310b5ad4f1a1a24294b22b47ca5a2c8804"
)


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
        if not trusted_command(claim.resolved_config) and not same_descriptor(
            dict(claim.resolved_config), feedback_config()
        ):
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
    resolved: JsonObject | None = None
    command: CommandProfile | None = None

    @property
    def extension(self) -> PersonalExtension | None:
        return personal_extension(self.source.config or {})

    @property
    def builtin(self) -> bool:
        return (
            self.source.config is not None and self.source.config != feedback_config()
        )

    @property
    def revision(self) -> str:
        if self.command is not None:
            return self.command.digest
        extension = self.extension
        if isinstance(extension, Module):
            return extension.sha256
        return report_revision(builtin=self.builtin)

    def sealed(self, claim: WorkerClaim, installation: FirstAgentInstallation) -> bytes:
        check_personal_grant(claim, installation, "command")
        source = self.source
        if self.command is not None and (
            claim.resolved_rev != source.resolved_rev
            or workspace_change(claim.resolved_config, self.summaries)[1]
            != source.patch_sha256
        ):
            raise FirstAgentMismatch()
        workspace = claim.resolved_config.get("workspace")
        linked = (
            isinstance(workspace, dict) and workspace.get("from_ref") == "inputs.change"
        )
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
                    canonical_bytes(
                        {
                            key: val
                            for key, val in self.summaries[item.name].items()
                            if key != "patch_sha256"
                        }
                    )
                    if (linked or source.patch_sha256 is not None)
                    and item.name == "change"
                    else parse_structured_output(
                        self.summaries[item.name]
                    ).canonical_bytes()
                ).hexdigest()
                != item.summary_digest
                for item in source.inputs
            )
        ):
            raise FirstAgentMismatch()
        return source.report_request(claim.attempt_id, self.revision)

    def document(self) -> JsonObject:
        inputs = self.source.resolve(self.summaries)
        if self.command is None and self.builtin and self.source.config is not None:
            op, ports, spec = builtin_operation(self.source.config)
            return {"op": op, "ports": list(ports), "spec": spec, "inputs": inputs}
        return inputs

    def _worker_input(self) -> JsonObject:
        document = self.document()
        topics = self.source.topics
        if topics is None:
            return document
        return {
            "request": document,
            "topics": [list(row) for row in (*topics.prefix, topics.items)],
        }

    @property
    def supports_legacy_report(self) -> bool:
        if self.builtin:
            return False
        topics = self.source.topics
        if topics is not None:
            return topics.legacy and self.summaries.keys() == {"groups"}
        return self.summaries.keys() in (
            {"matches"},
            {"suggestions"},
            {"left", "right"},
        )

    def stdin(self) -> bytes:
        if self.resolved is not None:
            return canonical_bytes(self.resolved)
        if self.source.topics is not None and self.source.topics.legacy:
            return canonical_bytes(self.document())
        return canonical_bytes(self._worker_input())

    def verify_saved(self, value: JsonObject, revision: str) -> None:
        if revision != self.revision:
            legacy = (
                revision == LEGACY_FEEDBACK_REVISION and self.supports_legacy_report
            )
            if (
                revision in (PRIOR_BUILTIN_REVISION, MAPPED_BUILTIN_REVISION)
                and self.builtin
                and self.source.config is not None
                and self.command is None
            ):
                op, _, spec = builtin_operation(self.source.config)
                legacy = op in ("project", "merge", "compare", "publish", "wait")
                if revision == MAPPED_BUILTIN_REVISION:
                    legacy = (
                        legacy
                        or op in ("discover", "state_filter", "rank")
                        or op == "collect"
                        and "include_indices" not in spec
                        or op == "scatter"
                        and "commit_on" not in spec
                    )
            if not legacy:
                raise FeedbackInvalid()
        self.verify(value)

    def verify(self, value: JsonObject) -> None:
        if self.command is not None:
            config = self.source.config or {}
            project = pinned_workspace(config)
            change, digest = workspace_change(config, self.summaries)
            if (
                project is None
                or self.source.resolved_rev is None
                or digest != self.source.patch_sha256
                or value.get("passed") is not True
                or value.get("timed_out") is not False
                or type(value.get("exit_code")) is not int
                or value["exit_code"] != 0
                or type(duration := value.get("duration_ms")) is not int
                or duration < 0
                or value.get("repo") != project.repo
                or value.get("base_commit") != self.source.resolved_rev
                or change is not None
                and change.base_commit != self.source.resolved_rev
                or "change_commit" not in value
                or value["change_commit"] != (change.commit if change else None)
                or "patch_sha256" not in value
                or value["patch_sha256"] != digest
                or value.get("command_digest") != self.command.digest
                or any(
                    not isinstance(text := value.get(key), str)
                    or len(text.encode()) > 32768
                    for key in ("stdout_tail", "stderr_tail")
                )
            ):
                raise FeedbackInvalid()
            return
        spec = self.extension
        if spec is not None:
            if not valid_extension_output(spec, value) or (
                not isinstance(spec, Module | Discovery)
                and (self.resolved is None or not same_descriptor(value, self.resolved))
            ):
                raise FeedbackInvalid()
            return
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
            worker_report(dict(self._worker_input())), max_bytes=1024 * 1024
        )
        if not same_descriptor(value, expected):
            raise FeedbackInvalid()


@dataclass(frozen=True, slots=True, repr=False)
class ReportResult:
    payload: bytes
    duration_ms: int

    def checked(
        self, request: ReportRequest, *, revision: str | None = None
    ) -> tuple[JsonObject, JsonObject]:
        value = parse_json_object(
            parse_structured_output_json(self.payload).value, max_bytes=1024 * 1024
        )
        if revision is None:
            revision = request.revision
        request.verify_saved(value, revision)
        if request.command is not None and self.duration_ms != value.get("duration_ms"):
            raise FeedbackInvalid()
        return value, command_receipt(revision, self.duration_ms)
