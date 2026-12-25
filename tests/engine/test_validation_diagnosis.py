import pytest
from pydantic import ValidationError

from kora.engine.report_inputs import MissingSelection, SummarySource
from kora.ir.standard_schema_policy import SchemaDomain
from kora.ir.standard_schema_validation import validate_standard_schema
from kora.ir.structured_json import (
    MAX_JSON_BYTES,
    StructuredOutputValidationError,
    decode_json,
)
from kora.ir.transforms import InvalidTransform
from kora.ir.validation_diagnosis import ValidationDiagnosis
from tests.ir.standard_schema_cases import binding, source

PRIVATE = "private_canary"


@pytest.mark.parametrize(
    ("schema", "value", "path", "rule", "expected", "actual"),
    [
        (
            {
                "properties": {
                    "items": {"items": {"properties": {"count": {"type": "integer"}}}}
                }
            },
            {"items": [{}, {}, {"count": 120.5}]},
            "/items/2/count",
            "type",
            "integer",
            "number",
        ),
        (
            {"properties": {"a/b~c": {"maxLength": 16}}},
            {"a/b~c": PRIVATE * 3},
            "/a~1b~0c",
            "maxLength",
            "string (maxLength 16)",
            "string",
        ),
        (
            {
                "properties": {
                    "items": {
                        "additionalProperties": {
                            "properties": {"count": {"type": "integer"}}
                        }
                    }
                }
            },
            {"items": {PRIVATE: {"count": False}}},
            "/items",
            "type",
            "integer",
            "boolean",
        ),
        (
            {"properties": {"x": {"enum": [PRIVATE]}}},
            {"x": 3},
            "/x",
            "enum",
            None,
            "integer",
        ),
        (
            {"properties": {"x": {"const": PRIVATE}}},
            {"x": None},
            "/x",
            "const",
            None,
            "null",
        ),
        (
            {"properties": {"name": {}}, "required": ["name"]},
            {PRIVATE: 3},
            "/name",
            "required",
            None,
            None,
        ),
        (
            {"additionalProperties": False},
            {PRIVATE: PRIVATE},
            "",
            "additionalProperties",
            None,
            "object",
        ),
    ],
)
def test_schema_diagnosis_only_names_declared_fields(
    schema: object,
    value: object,
    path: str,
    rule: str,
    expected: str | None,
    actual: str | None,
) -> None:
    candidate = source(schema)

    result = validate_standard_schema(value, candidate, SchemaDomain.OUTPUT, binding())

    assert result.outcome == "invalid"
    assert result.issue is not None
    assert result.issue.field_path == "output"
    diagnosis = result.issue.diagnosis
    assert diagnosis is not None
    assert diagnosis.stage == "schema"
    assert (
        diagnosis.instance_path,
        diagnosis.rule,
        diagnosis.expected,
        diagnosis.actual,
    ) == (path, rule, expected, actual)
    assert PRIVATE not in diagnosis.model_dump_json()
    assert diagnosis.line is diagnosis.column is None


@pytest.mark.parametrize(
    ("raw", "rule", "position"),
    [
        (b'{\n"key": }', "invalid_json", (2, 8)),
        (b"[" * 17 + b"]" * 17, "depth_limit", (None, None)),
        (b" " * (MAX_JSON_BYTES + 1), "size_limit", (None, None)),
    ],
    ids=["syntax", "depth", "size"],
)
def test_parse_diagnosis_has_only_observed_positions(
    raw: bytes,
    rule: str,
    position: tuple[int | None, int | None],
) -> None:
    with pytest.raises(StructuredOutputValidationError) as error:
        decode_json(raw)

    diagnosis = error.value.diagnosis
    assert diagnosis is not None
    assert diagnosis.stage == "parse"
    assert diagnosis.rule == rule
    assert (diagnosis.line, diagnosis.column) == position


def test_missing_selection_uses_declared_port_only() -> None:
    request = SummarySource(
        "run",
        "version",
        "step",
        (),
        {},
        {"scan": {"source": "run_parameter", "path": [PRIVATE]}},
    )

    with pytest.raises(MissingSelection) as error:
        request.resolve({})

    assert error.value.diagnosis == ValidationDiagnosis(
        stage="input_selection", rule="missing_input", instance_path="/scan"
    )
    assert PRIVATE not in repr(error.value)


@pytest.mark.parametrize("field", ["actual", "rule", "expected", "message"])
def test_arbitrary_diagnostic_strings_are_refused(field: str) -> None:
    data = {"stage": "schema", "rule": "type", field: PRIVATE}

    with pytest.raises(ValidationError) as error:
        ValidationDiagnosis.model_validate(data)

    assert PRIVATE not in str(error.value)


def test_broken_binding_is_not_reported_as_a_missing_input() -> None:
    request = SummarySource(
        "run",
        "version",
        "step",
        (),
        {},
        {"scan": {"source": "run_parameter", "path": ["bad-key"]}},
    )

    with pytest.raises(InvalidTransform) as error:
        request.resolve({})

    assert not isinstance(error.value, MissingSelection)
