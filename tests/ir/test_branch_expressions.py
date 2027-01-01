import gc
import json
from copy import deepcopy
from weakref import ref

import pytest

from kora.cel import CheckedExpression, Environment, SchemaTypes
from kora.cel.tree import Node
from kora.ir import (
    GraphDocument,
    export_ir,
    validate_approval_response_predicates,
    validate_branch_expressions,
    validate_expression_syntax,
    validate_retry_expressions,
    validate_wait_expressions,
)
from kora.ir.agent_workspace import (
    MAX_COMMAND_ARGV,
    TRUSTED_COMMAND_REPORT_SCHEMA,
    trusted_command_report_schema,
)
from kora.ir.approval_inputs import DirectInputContexts
from kora.ir.expression_contexts import InputParameterContexts
from kora.ir.json import JsonObject
from kora.ir.personal_dag import dag_issue
from tests.ir.approval_default_cases import gate, saved_form
from tests.ir.approval_input_cases import unavailable_inputs
from tests.ir.branch_expression_cases import SCHEMA, branch, branch_document
from tests.ir.graph_link_cases import node as graph_node
from tests.ir.inline_schema_cases import document_for
from tests.ir.trigger_expression_cases import expensive
from tests.ir.wait_expression_cases import wait as wait_node


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize(
    ("when", "reason", "valid"),
    [
        ("inputs.data.ok && params.ok", "inputs.data.label", True),
        ('params.mode == "run"', "params.label", True),
        ("true", '"literal"', True),
        ("1", '"literal"', False),
        ('"literal"', '"literal"', False),
        ("true", "false", False),
        ("true", "1", False),
        ("true", "null", False),
        ("response.ok", '"literal"', False),
        ("payload.ok", '"literal"', False),
        ("observation.ok", '"literal"', False),
        ("outputs.ok", '"literal"', False),
        ("inputs.data.missing", '"literal"', False),
        ('params.mode == "missing"', '"literal"', False),
        ("inputs == null", '"literal"', False),
        ("[1].exists(params, true)", '"literal"', False),
        ("[1].exists(inputs, true)", '"literal"', False),
    ],
)
def test_branch_fields_use_declared_context_and_required_result_types(
    nested: bool, when: str, reason: str, valid: bool
) -> None:
    document = branch_document(when, reason, nested=nested)
    original = export_ir(document)

    result = validate_branch_expressions(document)

    assert result.branch_expressions_complete
    assert result.branch_expressions_valid is valid
    assert result.expressions_seen == result.expressions_checked == 2
    assert result.branches_checked == 1
    assert result.definitions_checked == int(nested)
    assert bool(result.diagnostics.errors) is not valid
    prefix = ("graph", "subgraphs", "unused") if nested else ("graph",)
    assert all(
        error.code == "IR011"
        and error.path is not None
        and error.path[: len(prefix) + 2] == (*prefix, "nodes", "branch")
        and error.location is not None
        and (error.location.file, error.location.line) == ("branch.py", 7)
        and error.node == "branch"
        for error in result.diagnostics.errors
    )
    assert export_ir(document) == original


@pytest.mark.parametrize(
    ("when", "valid"),
    [("inputs.data.ok", False), ("has(inputs.data) && inputs.data.ok", True)],
)
def test_branch_preserves_optional_input_guard_rules(when: str, valid: bool) -> None:
    document = branch_document(when, optional=True)

    result = validate_branch_expressions(document)

    assert result.branch_expressions_complete
    assert result.branch_expressions_valid is valid


@pytest.mark.parametrize("schema", [None, {}])
def test_branch_parameter_omission_and_explicit_dynamic_schema_remain_distinct(
    schema: JsonObject | None,
) -> None:
    document = document_for(params=schema, nodes={"branch": branch("params.anything")})

    result = validate_branch_expressions(document)

    assert result.branch_expressions_complete
    assert result.branch_expressions_valid is (schema == {})


def test_branch_checks_dormant_reasons_and_non_bmp_offsets() -> None:
    text = '"😀" == "😀" ? missing : "reason"'
    document = branch_document("false", text, "true")

    result = validate_branch_expressions(document)

    assert result.expressions_seen == result.expressions_checked == 3
    assert result.branch_expressions_complete
    assert not result.branch_expressions_valid
    assert [(error.path, error.offset) for error in result.diagnostics.errors] == [
        (
            ("graph", "nodes", "branch", "config", "cases", 0, "reason"),
            text.index("missing"),
        ),
        (("graph", "nodes", "branch", "config", "else_reason"), 0),
    ]


def test_branch_preserves_incomplete_prerequisites_and_independent_errors() -> None:
    document = document_for(
        params={"$ref": "https://example.invalid/private-schema"},
        nodes={
            "literal": branch("true", '"reason"', inputs=unavailable_inputs()),
            "schema": branch("params.ok"),
            "context": branch("inputs.unknown", inputs=unavailable_inputs()),
            "syntax": branch("true &&"),
            "invalid": branch("unknown"),
        },
    )

    result = validate_branch_expressions(document)
    syntax = validate_expression_syntax(document)

    assert not result.branch_expressions_complete
    assert not result.branch_expressions_valid
    assert result.expressions_seen == 6
    assert result.expressions_checked == 3
    assert (
        result.syntax_unresolved
        == result.context_unresolved
        == result.schema_unresolved
        == 1
    )
    assert len(result.diagnostics.errors) == len(syntax.diagnostics.errors) == 1
    assert result.diagnostics.errors[0].path == (
        "graph",
        "nodes",
        "invalid",
        "config",
        "cases",
        0,
        "when",
    )


def test_branch_preserves_existing_logical_cost_refusal() -> None:
    document = document_for(
        params={},
        nodes={"branch": branch(expensive().replace("observation", "params"))},
    )

    result = validate_branch_expressions(document)

    assert result.branch_expressions_complete
    assert not result.branch_expressions_valid
    assert result.diagnostics.errors[0].code == "IR027"


def test_branch_diagnostics_are_shared_bounded_and_content_free() -> None:
    marker = "private_branch_expression_content"
    document = document_for(nodes={f"branch{i}": branch(marker) for i in range(1002)})

    result = validate_branch_expressions(document)
    encoded = json.dumps(
        [error.model_dump(mode="json") for error in result.diagnostics.errors]
    )

    assert len(result.diagnostics.errors) == 1000
    assert result.diagnostics.errors_omitted == 2
    assert not result.branch_expressions_complete
    assert not result.branch_expressions_valid
    assert marker not in encoded


def test_branch_shared_context_reuses_parameter_mapping_across_fields() -> None:
    one = branch_document("params.ok", "params.label", "params.label")
    many = document_for(
        params=SCHEMA,
        nodes={
            f"branch{i}": branch("params.ok", "params.label", "params.label")
            for i in range(100)
        },
    )

    single = validate_branch_expressions(one)
    repeated = validate_branch_expressions(many)

    assert single.branch_expressions_valid
    assert repeated.branch_expressions_valid
    assert repeated.schema_steps == single.schema_steps
    assert repeated.checker_steps == single.checker_steps * 100
    assert repeated.expressions_seen == repeated.expressions_checked == 300


@pytest.mark.parametrize("source", ["params.ok", "unknown", "true &&"])
def test_branch_result_releases_context_and_document(source: str) -> None:
    document = branch_document(source)
    document_ref = ref(document)
    owned = (
        InputParameterContexts
        | DirectInputContexts
        | SchemaTypes
        | CheckedExpression
        | Environment
        | Node
    )
    gc.collect()
    baseline = sum(isinstance(value, owned) for value in gc.get_objects())

    result = validate_branch_expressions(document)
    del document
    gc.collect()
    remaining = sum(isinstance(value, owned) for value in gc.get_objects())

    assert document_ref() is None
    assert remaining == baseline
    assert result.expressions_seen == 1


_REPORT_CONTRACTS: dict[str, dict[str, object]] = {
    "StructuredOutput": {"builtin_revision": "1"},
    "CommandResult": {"builtin_revision": "1"},
}


def _report_binding(
    path: str | None = None, *, type_name: str = "StructuredOutput"
) -> dict[str, object]:
    binding: dict[str, object] = {
        "from": "check",
        "output": "report",
        "type": type_name,
    }
    if path is not None:
        binding["path"] = path
    return binding


def _trusted_command_node(
    *,
    cmd: list[str] | None = None,
    workspace: dict[str, object] | None = None,
    timeout_seconds: int | None = 90,
    extra_config: dict[str, object] | None = None,
    outputs: dict[str, object] | None = None,
    retry: dict[str, object] | None = None,
) -> dict[str, object]:
    config: dict[str, object] = {
        "cmd": ["kora-profile", "suite"] if cmd is None else cmd,
        "workspace": (
            {"repo": "project", "rev": "master"} if workspace is None else workspace
        ),
    }
    if timeout_seconds is not None:
        config["timeout_seconds"] = timeout_seconds
    if extra_config is not None:
        config.update(extra_config)
    node: dict[str, object] = {
        "kind": "command",
        "config": config,
        "outputs": (
            {
                "result": {"type": "CommandResult"},
                "report": {
                    "type": "StructuredOutput",
                    "schema": TRUSTED_COMMAND_REPORT_SCHEMA,
                },
            }
            if outputs is None
            else outputs
        ),
    }
    if retry is not None:
        node["retry"] = retry
    return node


@pytest.mark.parametrize(
    ("cmd", "workspace"),
    [
        (["kora-profile", "suite"], {"repo": "project", "rev": "master"}),
        (["pytest", "-q"], {"repo": "project", "rev": "master"}),
        (
            ["kora-profile", "suite"],
            {"repo": "project", "rev": "master", "from_ref": "inputs.change"},
        ),
    ],
)
@pytest.mark.parametrize(
    ("path", "when", "valid", "schema_unresolved"),
    [
        ("passed", "inputs.value", True, 0),
        ("passed", "inputs.value == 0", False, 0),
        ("exit_code", "inputs.value == 0", True, 0),
        ("exit_code", "inputs.value", False, 0),
        (None, "inputs.value.passed && inputs.value.exit_code == 0", True, 0),
        (None, "inputs.value.missing", False, 0),
        ("missing", "inputs.value", False, 1),
    ],
)
def test_trusted_command_report_without_output_file_resolves_in_branches(
    cmd: list[str],
    workspace: dict[str, object],
    path: str | None,
    when: str,
    valid: bool,
    schema_unresolved: int,
) -> None:
    document = document_for(
        contracts=_REPORT_CONTRACTS,
        nodes={
            "check": _trusted_command_node(cmd=cmd, workspace=workspace),
            "branch": branch(when, inputs={"value": _report_binding(path)}),
        },
    )

    result = validate_branch_expressions(document)

    assert result.context_unresolved == 0
    assert result.schema_unresolved == schema_unresolved
    assert result.branch_expressions_complete is (schema_unresolved == 0)
    assert result.branch_expressions_valid is valid


def test_trusted_command_report_without_output_file_resolves_other_cel_contexts() -> (
    None
):
    binding = _report_binding()
    nodes: dict[str, dict[str, object]] = {
        "check": _trusted_command_node(
            retry={"predicate": "has(outputs.report) && outputs.report.passed"}
        ),
        "after": graph_node(
            "timer",
            inputs={"check": binding},
            retry={"predicate": "inputs.check.exit_code == 0"},
        ),
        "wait": wait_node("inputs.check.passed", inputs={"check": binding}),
        "poll": wait_node(
            "inputs.check.exit_code == 0", poll=True, inputs={"check": binding}
        ),
        "gate": gate(None, "inputs.check.passed", inputs={"check": binding}),
    }
    document = document_for(contracts=_REPORT_CONTRACTS, nodes=nodes)

    retries = validate_retry_expressions(document)
    waits = validate_wait_expressions(document)
    approvals = validate_approval_response_predicates(document)

    assert retries.retry_expressions_valid
    assert retries.expressions_checked == 2
    assert waits.wait_expressions_valid
    assert waits.expressions_checked == 2
    assert approvals.approval_predicates_valid
    assert approvals.predicates_checked == 1


@pytest.mark.parametrize(
    "case",
    [
        "missing_timeout",
        "empty_repo",
        "extra_env",
        "shell_cmd",
        "builtin_cmd",
        "bad_profile",
        "extension_field",
        "workspace_extension",
        "untyped_report",
        "non_object_schema",
        "spoofed_exit_code",
        "partial_schema",
        "open_additional_properties",
        "extra_output_property",
        "custom_type",
        "three_outputs",
        "collect_report",
    ],
)
def test_untrusted_or_malformed_command_without_output_file_remains_unresolved(
    case: str,
) -> None:
    contracts: dict[str, dict[str, object]] = dict(_REPORT_CONTRACTS)
    cmd: list[str] | None = None
    workspace: dict[str, object] | None = None
    extra_config: dict[str, object] | None = None
    outputs: dict[str, object] | None = None
    if case == "empty_repo":
        workspace = {"repo": ""}
    elif case == "extra_env":
        extra_config = {"env": {"A": "1"}}
    elif case == "shell_cmd":
        cmd = ["sh", "-c", "true"]
    elif case == "builtin_cmd":
        cmd = ["kora-builtin", "--version"]
    elif case == "bad_profile":
        cmd = ["kora-profile", "suite", "extra"]
    elif case == "extension_field":
        extra_config = {"x-extra": 1}
    elif case == "workspace_extension":
        workspace = {"repo": "project", "rev": "master", "x-extra": 1}
    elif case == "untyped_report":
        outputs = {
            "result": {"type": "CommandResult"},
            "report": {"type": "StructuredOutput"},
        }
    elif case == "non_object_schema":
        outputs = {
            "result": {"type": "CommandResult"},
            "report": {"type": "StructuredOutput", "schema": {"type": "boolean"}},
        }
    elif case == "spoofed_exit_code":
        spoofed = deepcopy(TRUSTED_COMMAND_REPORT_SCHEMA)
        properties = spoofed["properties"]
        assert isinstance(properties, dict)
        properties["exit_code"] = {"type": "boolean"}
        outputs = {
            "result": {"type": "CommandResult"},
            "report": {"type": "StructuredOutput", "schema": spoofed},
        }
    elif case == "partial_schema":
        outputs = {
            "result": {"type": "CommandResult"},
            "report": {
                "type": "StructuredOutput",
                "schema": {
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "type": "object",
                    "properties": {
                        "passed": {"type": "boolean"},
                        "exit_code": {"type": "integer"},
                    },
                    "required": ["passed", "exit_code"],
                    "additionalProperties": False,
                },
            },
        }
    elif case == "open_additional_properties":
        open_schema = deepcopy(TRUSTED_COMMAND_REPORT_SCHEMA)
        open_schema["additionalProperties"] = True
        outputs = {
            "result": {"type": "CommandResult"},
            "report": {"type": "StructuredOutput", "schema": open_schema},
        }
    elif case == "extra_output_property":
        outputs = {
            "result": {"type": "CommandResult"},
            "report": {
                "type": "StructuredOutput",
                "schema": trusted_command_report_schema({"type": "object"}),
            },
        }
    elif case == "custom_type":
        contracts["example/Custom"] = saved_form(
            {
                "type": "object",
                "properties": {"passed": {"type": "boolean"}},
                "required": ["passed"],
            }
        )
        outputs = {
            "result": {"type": "CommandResult"},
            "report": {"type": "example/Custom"},
        }
    elif case == "three_outputs":
        outputs = {
            "result": {"type": "CommandResult"},
            "report": {
                "type": "StructuredOutput",
                "schema": TRUSTED_COMMAND_REPORT_SCHEMA,
            },
            "extra": {"type": "StructuredOutput"},
        }
    elif case == "collect_report":
        outputs = {
            "result": {"type": "CommandResult"},
            "report": {
                "type": "StructuredOutput",
                "collect": "items",
                "schema": TRUSTED_COMMAND_REPORT_SCHEMA,
            },
        }
    binding = _report_binding(
        type_name="example/Custom" if case == "custom_type" else "StructuredOutput"
    )
    node = _trusted_command_node(
        cmd=cmd,
        workspace=workspace,
        timeout_seconds=None if case == "missing_timeout" else 90,
        extra_config=extra_config,
        outputs=outputs,
        retry={"predicate": "has(outputs.report) && outputs.report.passed"},
    )
    nodes: dict[str, dict[str, object]] = {
        "check": node,
        "branch": branch(
            "inputs.check.exit_code"
            if case == "spoofed_exit_code"
            else "inputs.check.passed",
            inputs={"check": binding},
        ),
        "wait": wait_node("inputs.check.passed", inputs={"check": binding}),
        "gate": gate(None, "inputs.check.passed", inputs={"check": binding}),
    }
    document = document_for(contracts=contracts, nodes=nodes)

    branches = validate_branch_expressions(document)
    retries = validate_retry_expressions(document)
    waits = validate_wait_expressions(document)
    approvals = validate_approval_response_predicates(document)

    assert branches.context_unresolved == 1
    assert branches.expressions_checked == 0
    assert retries.context_unresolved == 1
    assert retries.expressions_checked == 0
    assert waits.context_unresolved == 1
    assert waits.expressions_checked == 0
    assert approvals.context_unresolved == 1
    assert approvals.predicates_checked == 0


def test_literal_kora_builtin_command_preserves_personal_dag_admission() -> None:
    document = GraphDocument.model_validate(
        {
            "ir_version": "1.0",
            "type_contracts": _REPORT_CONTRACTS,
            "graph": {
                "id": "graph",
                "namespace": "default",
                "nodes": {
                    "check": _trusted_command_node(cmd=["kora-builtin", "--version"])
                    | {
                        "inputs": {
                            "data": {"from": "$params", "type": "StructuredOutput"}
                        }
                    },
                },
            },
            "runtime": {"runtime": "local", "vcs": "git"},
        }
    )

    issue = dag_issue(document.graph)

    assert issue is None


@pytest.mark.parametrize("length", [MAX_COMMAND_ARGV, MAX_COMMAND_ARGV + 1])
def test_trusted_command_argv_limit_matches_single_bound(length: int) -> None:
    cmd = ["pytest", *("-q",) * (length - 1)]
    check = _trusted_command_node(cmd=cmd) | {
        "inputs": {"data": {"from": "$params", "type": "StructuredOutput"}}
    }
    dag_doc = GraphDocument.model_validate(
        {
            "ir_version": "1.0",
            "type_contracts": _REPORT_CONTRACTS,
            "graph": {"id": "graph", "namespace": "default", "nodes": {"check": check}},
            "runtime": {"runtime": "local", "vcs": "git"},
        }
    )
    branch_doc = document_for(
        contracts=_REPORT_CONTRACTS,
        nodes={
            "check": check,
            "branch": branch("inputs.ok", inputs={"ok": _report_binding("passed")}),
        },
    )

    branches = validate_branch_expressions(branch_doc)
    issue = dag_issue(dag_doc.graph)

    within = length <= MAX_COMMAND_ARGV
    assert branches.branch_expressions_valid is within
    assert branches.context_unresolved == int(not within)
    assert (issue is None) is within
    if issue is not None:
        assert issue.message == "Use static arguments and a direct executable."
