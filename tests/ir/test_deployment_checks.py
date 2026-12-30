from dataclasses import replace
from hashlib import sha256
from typing import cast

import pytest

from kora.ir.agent_secrets import UNENFORCED
from kora.ir.deployment_checks import (
    INSTALLATION_HINT,
    DeploymentSelection,
    check_authored_document,
    check_deployment_document,
)
from kora.ir.diagnostics import Diagnostic
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject
from tests.api.deployment_cases import (
    DEFAULT_POLICY,
    HARNESS,
    skeleton_ir,
    unresolved_predicate,
)
from tests.api.deployment_cases import SELECTION as SKELETON_SELECTION
from tests.engine.graph_output_cases import child
from tests.ir.first_slice_configuration_cases import (
    chain_document,
    installable_chain_nodes,
)

SELECTION = DeploymentSelection("claude", UNENFORCED)
EMPTY_FILE = {
    "name": "check.sh",
    "sha256": "sha256:" + sha256(b"").hexdigest(),
    "size": 0,
    "executable": True,
}


def config(nodes: dict[str, dict[str, object]], name: str) -> dict[str, object]:
    return cast("dict[str, object]", nodes[name]["config"])


def findings(
    errors: tuple[Diagnostic, ...],
) -> set[tuple[str, tuple[str | int, ...] | None]]:
    return {(error.code, error.path) for error in errors}


def test_deployment_checks_accept_the_skeleton_chain() -> None:
    document = chain_document(installable_chain_nodes())

    result = check_deployment_document(document, SELECTION, DEFAULT_POLICY)

    assert result.deployable
    assert result.complete
    assert result.diagnostics.errors == result.diagnostics.warnings == ()
    assert result.diagnostics.errors_omitted == 0


@pytest.mark.parametrize("team", [False, True])
def test_local_profiles_explain_the_limit_on_executable_commands(team: bool) -> None:
    nodes = installable_chain_nodes()
    config(nodes, "gate")["cmd"] = ["pytest", "private-shipment-check"]
    document = chain_document(nodes)
    selected = DeploymentSelection(
        "claude", UNENFORCED, personal=not team, team_agent=team, local_team=team
    )

    result = check_deployment_document(document, selected, DEFAULT_POLICY)

    assert not result.deployable
    (refusal,) = [
        error
        for error in result.diagnostics.errors
        if error.code == "IR028" and error.path == ("graph", "nodes")
    ]
    assert refusal.hint is not None
    assert "arbitrary commands" in refusal.hint
    assert ("node.step" in refusal.hint) is not team
    assert "private-shipment-check" not in str(result.diagnostics)


def test_deployment_checks_collect_findings_from_every_pass() -> None:
    nodes = installable_chain_nodes()
    nodes["gate"]["inputs"] = {
        "change": {"type": "VcsRef", "from": "missing", "output": "change"}
    }
    config(nodes, "agent")["harness"] = "codex"
    config(nodes, "agent")["tool_policy"] = {"allow": ["Bash("]}
    config(nodes, "agent")["skills"] = ["private-skill"]
    document = chain_document(nodes)

    result = check_deployment_document(document, SELECTION, DEFAULT_POLICY)

    codes = {error.code for error in result.diagnostics.errors}
    assert not result.deployable
    assert result.complete
    assert {"IR002", "IR013", "IR018", "IR028"} <= codes


def test_authored_and_deployment_checks_report_the_same_link_location() -> None:
    nodes = installable_chain_nodes()
    nodes["gate"]["source"] = {"file": "graph.py", "line": 13}
    nodes["gate"]["depends_on"] = ["unknown"]
    document = chain_document(nodes)

    authored = check_authored_document(document)
    deployed = check_deployment_document(document, SELECTION, DEFAULT_POLICY)

    assert authored.complete
    assert deployed.complete
    assert authored.diagnostics == deployed.diagnostics
    (error,) = authored.diagnostics.errors
    assert (error.code, error.path) == (
        "IR002",
        ("graph", "nodes", "gate", "depends_on", 0),
    )
    assert error.location is not None
    assert (error.location.file, error.location.line) == ("graph.py", 13)


def test_deployment_checks_refuse_unselected_providers() -> None:
    nodes = installable_chain_nodes()
    config(nodes, "agent")["harness"] = "codex"
    config(nodes, "gate")["runtime"] = "docker"
    document = chain_document(nodes, runtime_fields={"runtime": "docker"})

    result = check_deployment_document(document, SELECTION, DEFAULT_POLICY)

    assert not result.deployable
    assert findings(result.diagnostics.errors) == {
        ("IR018", ("graph", "nodes", "agent", "config", "harness")),
        ("IR028", ("graph", "nodes", "gate", "config", "runtime")),
        ("IR028", ("runtime", "runtime")),
    }


@pytest.mark.parametrize(
    "selection",
    [
        DeploymentSelection("codex", UNENFORCED, team_agent=True, local_team=True),
        DeploymentSelection(
            "codex", UNENFORCED, team_agent=True, runtime_name="docker"
        ),
    ],
)
def test_discovery_never_expands_team_or_docker_pins(
    selection: DeploymentSelection,
) -> None:
    nodes = installable_chain_nodes()
    config(nodes, "agent")["harness"] = "pi"
    document = chain_document(nodes)
    installation = replace(selection, personal_harnesses=frozenset({"pi"}))

    result = check_deployment_document(document, installation, DEFAULT_POLICY)

    assert not result.deployable
    assert ("IR018", ("graph", "nodes", "agent", "config", "harness")) in findings(
        result.diagnostics.errors
    )


def test_deployment_checks_refuse_declared_command_files() -> None:
    nodes = installable_chain_nodes()
    config(nodes, "gate")["resources"] = [EMPTY_FILE]
    document = chain_document(nodes)

    result = check_deployment_document(document, SELECTION, DEFAULT_POLICY)

    assert not result.deployable
    assert ("IR028", ("graph", "nodes", "gate", "config", "resources")) in findings(
        result.diagnostics.errors
    )


def test_deployment_checks_accept_an_empty_command_file_list() -> None:
    nodes = installable_chain_nodes()
    config(nodes, "gate")["resources"] = []
    document = chain_document(nodes)

    result = check_deployment_document(document, SELECTION, DEFAULT_POLICY)

    assert result.deployable


def test_deployment_checks_report_unresolved_work_as_incomplete() -> None:
    document = GraphDocument.model_validate(unresolved_predicate())

    result = check_deployment_document(
        document, DeploymentSelection(HARNESS, UNENFORCED), DEFAULT_POLICY
    )

    assert not result.complete
    assert not result.deployable
    assert result.diagnostics.errors == ()


APPROVAL_PATH = ("graph", "nodes", "approve")


@pytest.mark.parametrize(
    ("changes", "expected_path"),
    [
        ({"inputs": {}}, ("inputs",)),
        (
            {
                "inputs": {
                    "gate": {
                        "type": "CommandResult",
                        "from": "gate",
                        "output": "result",
                    },
                    "other": {
                        "type": "CommandResult",
                        "from": "gate",
                        "output": "result",
                    },
                }
            },
            ("inputs",),
        ),
        ({"input": {"from": "agent"}}, ("inputs", "gate")),
        ({"input": {"from": "missing"}}, ("inputs", "gate")),
        ({"input": {"type": "StructuredOutput"}}, ("inputs", "gate")),
        ({"input": {"type": "VcsRef"}}, ("inputs", "gate")),
        ({"input": {"output": "other"}}, ("inputs", "gate")),
        ({"input": {"path": "exit_code"}}, ("inputs", "gate")),
        ({"input": {"optional": True}}, ("inputs", "gate")),
        ({"config": {"context": "inputs.gate.exit_code"}}, ("config", "context")),
        ({"config": {"channel": "slack"}}, ("config", "channel")),
        ({"config": {"binds": {}}}, ("config", "binds")),
        ({}, None),
        ({"config": {"context": "inputs.gate"}}, None),
        ({"config": {"context": "inputs['gate']"}}, None),
        ({"input": {"optional": False}}, None),
    ],
    ids=[
        "empty-inputs",
        "second-input",
        "agent-source",
        "missing-source",
        "structured-output",
        "other-type",
        "other-output",
        "input-path",
        "optional",
        "context-suffix",
        "channel",
        "binds",
        "omitted-context",
        "member",
        "string-index",
        "required-input",
    ],
)
def test_cli_approval_rechecks_exact_authored_context(
    changes: JsonObject, expected_path: tuple[str, ...] | None
) -> None:
    ir = skeleton_ir()
    approval = child(ir, "graph", "nodes", "approve")
    approval["depends_on"] = ["gate"]
    if "inputs" in changes:
        approval["inputs"] = changes["inputs"]
    if "input" in changes:
        child(approval, "inputs", "gate").update(child(changes, "input"))
    if "config" in changes:
        child(approval, "config").update(child(changes, "config"))
    document = GraphDocument.model_validate(ir)
    authored = document.model_dump()

    result = check_deployment_document(document, SKELETON_SELECTION, DEFAULT_POLICY)

    findings = [error for error in result.diagnostics.errors if error.code == "IR028"]
    assert [(error.code, error.path) for error in findings] == (
        [] if expected_path is None else [("IR028", APPROVAL_PATH + expected_path)]
    )
    assert all(error.hint == INSTALLATION_HINT for error in findings)
    assert document.model_dump() == authored
    if expected_path is None:
        assert result.deployable


def test_cli_approval_requires_an_input_declaration() -> None:
    ir = skeleton_ir()
    approval = child(ir, "graph", "nodes", "approve")
    del approval["inputs"]
    approval["depends_on"] = ["gate"]
    document = GraphDocument.model_validate(ir)

    result = check_deployment_document(document, SKELETON_SELECTION, DEFAULT_POLICY)

    assert [
        (error.code, error.path)
        for error in result.diagnostics.errors
        if error.code == "IR028"
    ] == [("IR028", APPROVAL_PATH + ("inputs",))]


def test_cli_approval_preserves_malformed_context_diagnostics() -> None:
    ir = skeleton_ir()
    child(ir, "graph", "nodes", "approve", "config")["context"] = "inputs["
    document = GraphDocument.model_validate(ir)

    result = check_deployment_document(document, SKELETON_SELECTION, DEFAULT_POLICY)

    assert [(error.code, error.path) for error in result.diagnostics.errors] == [
        ("IR011", APPROVAL_PATH + ("config", "context"))
    ]


@pytest.mark.parametrize(
    "context", ["params.gate", "inputs.other", "inputs[0]", "inputs"]
)
def test_cli_approval_leaves_invalid_context_paths_to_their_own_check(
    context: str,
) -> None:
    ir = skeleton_ir()
    child(ir, "graph", "nodes", "approve", "config")["context"] = context
    document = GraphDocument.model_validate(ir)

    result = check_deployment_document(document, SKELETON_SELECTION, DEFAULT_POLICY)

    assert [(error.code, error.path) for error in result.diagnostics.errors] == [
        ("IR002", APPROVAL_PATH + ("config", "context"))
    ]


@pytest.mark.parametrize(
    ("reads_heads", "binds", "change_override", "expected_paths"),
    [
        (
            False,
            {"vcs_ref": "inputs.change", "gate_digests": ["inputs.gate"]},
            None,
            [
                ("IR028", APPROVAL_PATH + ("config", "binds")),
                ("IR028", APPROVAL_PATH + ("inputs",)),
            ],
        ),
        (
            True,
            {"vcs_ref": "inputs.change", "gate_digests": ["inputs.gate"]},
            None,
            [],
        ),
        (
            True,
            {},
            None,
            [
                ("IR028", APPROVAL_PATH + ("config", "binds", "vcs_ref")),
                ("IR028", APPROVAL_PATH + ("inputs", "change")),
            ],
        ),
        (
            True,
            {"vcs_ref": "inputs.change", "gate_digests": ["inputs.gate"]},
            {"optional": True},
            [("IR028", APPROVAL_PATH + ("config", "binds", "vcs_ref"))],
        ),
        (
            True,
            {"vcs_ref": "inputs.change", "gate_digests": ["inputs.missing"]},
            None,
            [
                ("IR028", APPROVAL_PATH + ("config", "binds", "gate_digests", 0)),
                ("IR028", APPROVAL_PATH + ("inputs", "gate")),
            ],
        ),
        (
            True,
            {
                "vcs_ref": "inputs.change",
                "gate_digests": ["inputs.gate", "inputs.gate"],
            },
            None,
            [("IR028", APPROVAL_PATH + ("config", "binds", "gate_digests", 1))],
        ),
    ],
    ids=[
        "disabled-without-reads-heads",
        "valid-with-reads-heads",
        "missing-vcs-ref",
        "optional-vcs-ref",
        "invalid-gate-digest",
        "duplicate-gate-digest",
    ],
)
def test_cli_approval_binds_gate_respects_reads_heads(
    reads_heads: bool,
    binds: JsonObject,
    change_override: JsonObject | None,
    expected_paths: list[tuple[str, tuple[str | int, ...]]],
) -> None:
    from dataclasses import replace

    ir = skeleton_ir()
    approval = child(ir, "graph", "nodes", "approve")
    change_input: JsonObject = {
        "type": "VcsRef",
        "from": "agent",
        "output": "patch",
    }
    if change_override is not None:
        change_input.update(change_override)
    child(approval, "inputs")["change"] = change_input
    child(approval, "config")["binds"] = binds
    document = GraphDocument.model_validate(ir)
    selection = replace(SKELETON_SELECTION, reads_heads=reads_heads)

    result = check_deployment_document(document, selection, DEFAULT_POLICY)

    findings = [
        (error.code, error.path)
        for error in result.diagnostics.errors
        if error.code == "IR028"
    ]
    assert findings == expected_paths
