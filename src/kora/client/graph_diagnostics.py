from collections.abc import Generator
from contextlib import contextmanager
from typing import cast

from pydantic import ValidationError

from kora.client.documents import GraphDeployment, YamlLines
from kora.client.errors import ApiError, ClientError, Failure
from kora.ir.diagnostic_collection import DiagnosticCollection
from kora.ir.diagnostics import Diagnostic, SourceLocation
from kora.ir.json import JsonObject
from kora.models.errors import ApiErrorEnvelope, ValidationDetails


def _yaml_finding(finding: Diagnostic, lines: YamlLines) -> Diagnostic:
    path = finding.path
    line = lines.get(path) if path else None
    if line is None and path and path[-1] == "trigger_rule":
        line = lines.get(path[:-1])
    return Diagnostic(
        code=finding.code,
        message=finding.message,
        path=path,
        node=finding.node,
        location=SourceLocation(file="<yaml>", line=line) if line else None,
        offset=finding.offset,
        hint=finding.hint,
    )


class GraphValidationError(ApiError):
    def __init__(
        self,
        original: ApiError,
        deployment: GraphDeployment,
        details: ValidationDetails,
    ) -> None:
        body = original.body
        content = original.content
        lines = deployment.yaml_lines
        if lines is not None:
            from kora.ir.deployment_checks import merge_diagnostics

            mapped = DiagnosticCollection(
                errors=tuple(_yaml_finding(item, lines) for item in details.errors),
                warnings=tuple(_yaml_finding(item, lines) for item in details.warnings),
                errors_omitted=details.errors_omitted,
                warnings_omitted=details.warnings_omitted,
            )
            details = ValidationDetails.from_collection(merge_diagnostics((mapped,)))
            record = cast("JsonObject", original.body["error"])
            localized = ApiErrorEnvelope.model_validate(
                {"error": {**record, "details": details}}
            )
            body = cast("JsonObject", localized.model_dump(mode="json"))
            content = localized.model_dump_json().encode()
        self.deployment = deployment
        self.findings = details.errors
        super().__init__(
            original.status, original.code, body, content, original.correlation
        )


@contextmanager
def graph_diagnostics(deployment: GraphDeployment) -> Generator[None, None, None]:
    try:
        yield
    except ApiError as error:
        record = error.body.get("error")
        details = record.get("details") if isinstance(record, dict) else None
        if (
            error.code != "API003"
            or not isinstance(details, dict)
            or "errors" not in details
        ):
            raise
        try:
            validation = ValidationDetails.model_validate(details)
            failure = GraphValidationError(error, deployment, validation)
        except ValidationError:
            raise ClientError(
                Failure.STATUS_ENVELOPE, correlation=error.correlation
            ) from None
        raise failure from None
