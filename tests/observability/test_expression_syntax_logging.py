import pytest

from kora.ir import validate_expression_syntax
from kora.observability import Level, LoggingSettings
from tests.ir.expression_syntax_cases import predicates
from tests.ir.graph_link_cases import node
from tests.ir.inline_schema_cases import document_for
from tests.observability import unavailable_sink as sink
from tests.observability.conftest import (
    Configure,
    Pipe,
    configured_with_reader,
    finished_output,
)


@pytest.mark.parametrize("invalid", [False, True])
def test_expression_syntax_logging_is_content_free(
    configure: Configure, pipe: Pipe, capsys: pytest.CaptureFixture[str], invalid: bool
) -> None:
    marker = "private_expression_content"
    value = node(
        retry={"predicate": f"'{marker}'" + (" &&" if invalid else "")},
        inputs={
            "data": {
                "type": "StructuredOutput",
                "path": marker + ("." if invalid else ".value"),
            }
        },
        source={"file": marker + ".py", "line": 1},
    )
    graph = document_for(nodes={"subject": value})
    diagnostics = configured_with_reader(
        configure, pipe, LoggingSettings(level=Level.DEBUG)
    )

    result = validate_expression_syntax(graph)
    output = finished_output(diagnostics, pipe)

    records = [
        record
        for record in pipe.reader.records()
        if record["event"] == "ir.expression_syntax.completed"
    ]
    assert result.syntax_valid is not invalid
    assert len(records) == 1
    record = records[0]
    assert record["level"] == "INFO"
    assert record["component"] == "ir.validation"
    assert record["syntax_valid"] is not invalid
    assert record["errors"] == 2 * int(invalid)
    assert record["errors_omitted"] == record["definitions"] == record["triggers"] == 0
    assert record["nodes"] == record["expressions"] == record["paths"] == 1
    assert marker not in output
    assert all(marker not in error.message for error in result.diagnostics.errors)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("broken", [False, True])
def test_expression_syntax_result_survives_unavailable_sink(
    configure: Configure, pipe: Pipe, broken: bool
) -> None:
    graph = predicates(1, "true &&")
    expected = validate_expression_syntax(graph)
    diagnostics = sink.for_validation(configure, pipe, broken)

    for _ in range(2000):
        actual = validate_expression_syntax(graph)
        assert actual == expected
    snapshot, drained = sink.shutdown(diagnostics, pipe, broken)

    sink.assert_drained_after_drops(diagnostics, snapshot, drained)
