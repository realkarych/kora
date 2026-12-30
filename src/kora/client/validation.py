import re
from dataclasses import dataclass
from typing import Literal, cast

from pydantic import ValidationError

from kora.ir.json import JsonObject
from kora.ir.parameter_issue import ParameterRule
from kora.models.errors import ApiErrorCode
from kora.models.run_events import ULID_PATTERN

PathField = Literal["run_id", "artifact_id"]


@dataclass(frozen=True, slots=True)
class ArgumentIssue:
    field: str
    rule: ParameterRule | Literal["invalid_run_id", "invalid_artifact_id"]
    expected: str

    @property
    def message(self) -> str:
        return f"invalid {self.field} (expected {self.expected})"

    @property
    def details(self) -> JsonObject:
        return {"field_path": self.field, "rule": self.rule, "expected": self.expected}

    def envelope(self) -> JsonObject:
        return {
            "error": {
                "origin": "client",
                "code": ApiErrorCode.VALIDATION,
                "message": self.message,
                "location": None,
                "retryable": False,
                "details": self.details,
                "request_id": None,
            }
        }


def invalid_path_id(field: PathField, value: object) -> ArgumentIssue | None:
    if field == "run_id":
        if not isinstance(value, str) or not re.fullmatch(f"run_{ULID_PATTERN}", value):
            return ArgumentIssue(
                field, "invalid_run_id", "run_ followed by a 26-character ULID"
            )
    elif not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,255}", value):
        return ArgumentIssue(
            field,
            "invalid_artifact_id",
            "1-255 ASCII letters, digits, underscores or hyphens",
        )
    return None


LABEL_CHOICES = "the blind queue's outcomes or, if absent, the choices in instructions"
LABEL_EXPECTED = {
    "key": (
        "1-64 ASCII letters, digits, dots, underscores or hyphens "
        "starting with a letter or digit"
    ),
    "item": "a 26-character ULID from the blind queue",
    "revision": "the current queue revision (integer from 0 to 2)",
    "label": f"an object with only topic chosen from {LABEL_CHOICES}",
    "label.topic": f"a value from {LABEL_CHOICES}",
}


def invalid_label(
    error: ValidationError, command: object, *, nested: bool = False
) -> ArgumentIssue | None:
    if not isinstance(command, dict):
        return None
    fields = cast("dict[str, object]", command)
    if fields.get("action") != "label":
        return None
    for issue in error.errors(include_input=False, include_context=False):
        location = issue["loc"]
        if nested:
            if location[:1] != ("command",):
                continue
            location = location[1:]
        if not location:
            for name in ("key", "item", "revision", "label"):
                if fields.get(name) is None:
                    return ArgumentIssue(
                        name, ParameterRule.REQUIRED, LABEL_EXPECTED[name]
                    )
            return ArgumentIssue(
                "command",
                ParameterRule.ADDITIONAL_PROPERTIES,
                "only action, key, item, revision and label for a label action",
            )
        match location:
            case ("item" | "key" as field,):
                rule = ParameterRule.INVALID_ID
            case ("revision",):
                field = "revision"
                rule = {
                    "greater_than_equal": ParameterRule.MINIMUM,
                    "less_than_equal": ParameterRule.MAXIMUM,
                }.get(issue["type"], ParameterRule.TYPE)
            case ("label", "topic"):
                field = "label.topic"
                rule = ParameterRule.ENUM
            case ("label",):
                field = "label"
                rule = (
                    ParameterRule.ADDITIONAL_PROPERTIES
                    if issue["type"] == "diagnostic_field_unknown"
                    else ParameterRule.TYPE
                )
            case _:
                continue
        if issue["type"] == "missing":
            rule = ParameterRule.REQUIRED
        return ArgumentIssue(field, rule, LABEL_EXPECTED[field])
    return None
