import json
from collections.abc import Generator
from contextlib import contextmanager
from typing import cast

from pydantic import BaseModel, ValidationError

from kora.client.documents import GraphDeployment, YamlLines
from kora.client.errors import ApiError, ClientError, Failure
from kora.ir.diagnostic_collection import MAX_DIAGNOSTICS
from kora.ir.diagnostics import Diagnostic, SourceLocation
from kora.ir.json import JsonObject, JsonValue
from kora.models.errors import ValidationDetails


def _known_fields(value: JsonObject, model: type[BaseModel]) -> JsonObject:
    return {key: value[key] for key in model.model_fields if key in value}


def _known_finding(value: JsonValue) -> JsonValue:
    if not isinstance(value, dict):
        return value
    fields = _known_fields(value, Diagnostic)
    location = fields.get("location")
    if isinstance(location, dict):
        fields["location"] = _known_fields(location, SourceLocation)
    return fields


def _validate_details(details: JsonObject) -> ValidationDetails:
    fields = _known_fields(details, ValidationDetails)
    for key in ("errors", "warnings"):
        items = fields.get(key)
        if isinstance(items, list) and len(items) <= MAX_DIAGNOSTICS:
            fields[key] = [_known_finding(item) for item in items]
    return ValidationDetails.model_validate(fields)


def _yaml_finding(raw: JsonObject, finding: Diagnostic, lines: YamlLines) -> JsonObject:
    path = finding.path
    line = lines.get(path) if path else None
    if line is None and path and path[-1] == "trigger_rule":
        line = lines.get(path[:-1])
    location = raw.get("location")
    if line is None:
        return raw if location is None else {**raw, "location": None}
    fields = location if isinstance(location, dict) else {}
    return {**raw, "location": {**fields, "file": "<yaml>", "line": line}}


def _yaml_details(
    raw: JsonObject, details: ValidationDetails, lines: YamlLines
) -> JsonObject:
    mapped = raw.copy()
    for key, findings in (("errors", details.errors), ("warnings", details.warnings)):
        items = cast("list[JsonObject]", raw[key])
        mapped[key] = [
            _yaml_finding(item, finding, lines)
            for item, finding in zip(items, findings, strict=True)
        ]
    return mapped


class GraphValidationError(ApiError):
    def __init__(
        self,
        original: ApiError,
        deployment: GraphDeployment,
        raw: JsonObject,
    ) -> None:
        body: JsonObject = original.body
        content = original.content
        details = _validate_details(raw)
        lines = deployment.yaml_lines
        if lines is not None:
            mapped = _yaml_details(raw, details, lines)
            try:
                details = _validate_details(mapped)
            except ValidationError as error:
                issues = error.errors(include_input=False, include_context=False)
                if any(issue["type"] != "diagnostic_byte_limit" for issue in issues):
                    raise
                mapped = _yaml_details(raw, details, {})
                details = _validate_details(mapped)
            record = cast("JsonObject", body["error"])
            body = {**body, "error": {**record, "details": mapped}}
            content = json.dumps(
                body, ensure_ascii=False, allow_nan=False, separators=(",", ":")
            ).encode()
        self.deployment = deployment
        self.findings: tuple[Diagnostic, ...] = details.errors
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
            failure = GraphValidationError(error, deployment, details)
        except ValidationError:
            raise ClientError(
                Failure.STATUS_ENVELOPE, correlation=error.correlation
            ) from None
        raise failure from None
