from enum import Enum

from kora.db.identifiers import is_identifier
from kora.ir.json import JsonObject
from kora.ir.parameter_issue import ParameterRule
from kora.ir.transforms import InvalidTransform, project, references
from kora.models.worker_claims import WorkerClaim
from kora.observability import CATALOG, EventSpec, FieldKind, Level, current_diagnostics

COMPONENT = CATALOG.register_component("standalone")
CLAUDE_LOGIN = CATALOG.register(
    EventSpec(
        "standalone.claude_login_required",
        COMPONENT,
        Level.WARNING,
        "Check Claude Code sign-in with claude auth status.",
        {},
    )
)
ARTIFACT_INVALID = CATALOG.register(
    EventSpec(
        "standalone.personal_artifact_invalid",
        COMPONENT,
        Level.WARNING,
        "personal step artifact validation failed",
        {"reason": FieldKind.STRING},
    )
)


class ArtifactIssue(Enum):
    MISSING_FIELD = "missing_field"
    COALESCE = "coalesce_requires_one_input"
    SCHEMA = "output_schema_mismatch"
    ENUM = "output_schema_enum"
    CONST = "output_schema_const"
    REQUIRED = "output_schema_required"
    TYPE = "output_schema_type"
    ADDITIONAL = "output_schema_additional_properties"


def schema_issue(rule: ParameterRule | None) -> ArtifactIssue | None:
    if rule is None:
        return None
    return {
        ParameterRule.ENUM: ArtifactIssue.ENUM,
        ParameterRule.CONST: ArtifactIssue.CONST,
        ParameterRule.REQUIRED: ArtifactIssue.REQUIRED,
        ParameterRule.TYPE: ArtifactIssue.TYPE,
        ParameterRule.ADDITIONAL_PROPERTIES: ArtifactIssue.ADDITIONAL,
    }.get(rule, ArtifactIssue.SCHEMA)


def projection_issue(document: JsonObject) -> ArtifactIssue | None:
    spec = document.get("spec")
    inputs = document.get("inputs")
    if (
        document.get("op") != "project"
        or not isinstance(spec, dict)
        or not isinstance(inputs, dict)
    ):
        return None
    try:
        for expression in spec.values():
            paths = references(expression)
            if not paths:
                continue
            active = [path for path in paths if path.partition(".")[0] in inputs]
            if len(active) != 1:
                if isinstance(expression, dict):
                    return ArtifactIssue.COALESCE
                return ArtifactIssue.MISSING_FIELD
            project(inputs, active[0])
    except InvalidTransform as error:
        if error.args == ("missing_field",):
            return ArtifactIssue.MISSING_FIELD
    return None


def log_artifact_issue(claim: WorkerClaim, issue: ArtifactIssue) -> None:
    diagnostics = current_diagnostics()
    if (
        diagnostics is None
        or not is_identifier(claim.run_id)
        or not is_identifier(claim.attempt_id)
        or type(issue) is not ArtifactIssue
    ):
        return
    diagnostics.logger(COMPONENT).bind(
        run_id="run_" + claim.run_id, attempt_id="att_" + claim.attempt_id
    ).emit(ARTIFACT_INVALID, reason=issue.value)


def log_claude_login_required(claim: WorkerClaim) -> None:
    diagnostics = current_diagnostics()
    if (
        diagnostics is not None
        and is_identifier(claim.run_id)
        and is_identifier(claim.attempt_id)
    ):
        diagnostics.logger(COMPONENT).bind(
            run_id="run_" + claim.run_id, attempt_id="att_" + claim.attempt_id
        ).emit(CLAUDE_LOGIN)
