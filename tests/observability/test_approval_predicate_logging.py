import pytest

from kora.ir import validate_approval_response_predicates
from kora.ir.json import JsonObject
from kora.observability import Level, LoggingSettings
from tests.ir.approval_default_cases import decision_form, gate
from tests.ir.approval_input_cases import direct_document, producer, unavailable_inputs
from tests.ir.inline_schema_cases import document_for
from tests.observability import unavailable_sink as sink
from tests.observability.conftest import (
    Configure,
    Pipe,
    configured_with_reader,
    finished_output,
)


@pytest.mark.parametrize(
    ("parameters", "ending"),
    [
        ("response", "valid"),
        ("response", "invalid"),
        ("response", "syntax"),
        ("response", "context"),
        ("response", "schema"),
        ("declared", "valid"),
        ("declared", "invalid"),
        ("declared", "syntax"),
        ("declared", "context"),
        ("declared", "schema"),
        ("omitted", "valid"),
        ("omitted", "invalid"),
        ("omitted", "schema"),
    ],
)
def test_explicit_approval_logging_excludes_content(
    configure: Configure,
    pipe: Pipe,
    capsys: pytest.CaptureFixture[str],
    ending: str,
    parameters: str,
) -> None:
    marker = "private_explicit_approval_content"
    if ending == "schema":
        form: JsonObject = {"$ref": "https://example.invalid/" + marker}
    else:
        form = decision_form({"enum": ["approve"]})
        form["description"] = marker
        form["$defs"] = {marker: {"const": marker}}
    if parameters == "omitted":
        predicate = {
            "valid": "params == {} && '" + marker + "' != ''",
            "invalid": "params." + marker,
            "schema": "params == {}",
        }[ending]
    else:
        context = "response" if parameters == "response" else "params"
        predicate = {
            "valid": context + ".decision == 'approve'",
            "invalid": context + ".decision == '" + marker + "'",
            "syntax": "'" + marker + "' &&",
            "context": "inputs." + marker,
            "schema": context + ".decision == 'approve'",
        }[ending]
    document = document_for(
        params=form if parameters == "declared" else None,
        nodes={
            "gate": gate(
                form,
                predicate,
                source={"file": marker + ".py", "line": 1},
                **({"inputs": unavailable_inputs()} if ending == "context" else {}),
            )
        },
    )
    diagnostics = configured_with_reader(
        configure, pipe, LoggingSettings(level=Level.DEBUG)
    )

    result = validate_approval_response_predicates(document)
    output = finished_output(diagnostics, pipe)

    records = [
        record
        for record in pipe.reader.records()
        if record["event"] == "ir.approval_predicates.completed"
    ]
    assert len(records) == 1
    record = records[0]
    assert record["level"] == "INFO"
    assert record["component"] == "ir.validation"
    assert record["approval_predicates_valid"] is (ending == "valid")
    assert record["approval_predicates_complete"] is (ending in {"valid", "invalid"})
    assert record["errors"] == int(ending == "invalid")
    assert record["errors_omitted"] == record["definitions"] == 0
    assert record["nodes"] == record["human_inputs"] == record["predicates_seen"] == 1
    assert record["predicates_checked"] == int(ending in {"valid", "invalid"})
    assert record["syntax_unresolved"] == int(ending == "syntax")
    assert record["context_unresolved"] == int(ending == "context")
    assert record["schema_unresolved"] == int(ending == "schema")
    assert record["schema_steps"] == result.schema_steps
    assert record["checker_steps"] == result.checker_steps
    assert marker not in output
    assert all(marker not in error.message for error in result.diagnostics.errors)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("broken", [False, True])
@pytest.mark.parametrize("parameters", ["response", "declared", "omitted", "inputs"])
def test_explicit_approval_survives_unavailable_sink(
    configure: Configure, pipe: Pipe, broken: bool, parameters: str
) -> None:
    declared: JsonObject = {
        "properties": {"ok": {"type": "boolean"}},
        "required": ["ok"],
    }
    if parameters == "inputs":
        document = direct_document("inputs.data.ok == 0", producer(schema=declared))
    else:
        document = document_for(
            params=None if parameters == "omitted" else declared,
            nodes={
                "gate": gate({}, "0" if parameters == "response" else "params.ok == 0")
            },
        )
    expected = validate_approval_response_predicates(document)
    diagnostics = sink.for_validation(configure, pipe, broken)

    for _ in range(2000):
        actual = validate_approval_response_predicates(document)
        assert actual == expected
    snapshot, drained = sink.shutdown(diagnostics, pipe, broken)

    sink.assert_drained_after_drops(diagnostics, snapshot, drained)


@pytest.mark.parametrize("invalid", [False, True])
def test_direct_approval_input_logging_excludes_schema_and_expression_content(
    configure: Configure,
    pipe: Pipe,
    capsys: pytest.CaptureFixture[str],
    invalid: bool,
) -> None:
    marker = "private_input_schema_content"
    schema: JsonObject = {
        "properties": {marker: {"enum": [marker]}},
        "required": [marker],
    }
    predicate = (
        "inputs.data." + marker + " == '" + ("wrong" if invalid else marker) + "'"
    )
    document = direct_document(predicate, producer(schema=schema))
    diagnostics = configured_with_reader(
        configure, pipe, LoggingSettings(level=Level.DEBUG)
    )

    result = validate_approval_response_predicates(document)
    output = finished_output(diagnostics, pipe)

    records = [
        record
        for record in pipe.reader.records()
        if record["event"] == "ir.approval_predicates.completed"
    ]
    assert len(records) == 1
    assert records[0]["predicates_checked"] == 1
    assert records[0]["nodes"] == 2
    assert records[0]["errors"] == int(invalid)
    assert records[0]["approval_predicates_complete"] is True
    assert result.approval_predicates_valid is not invalid
    assert marker not in output
    assert all(marker not in error.message for error in result.diagnostics.errors)
    assert capsys.readouterr().out == ""
