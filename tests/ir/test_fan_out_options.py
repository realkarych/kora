from copy import deepcopy
from pathlib import Path
from typing import cast

import pytest

from kora.graph import CompiledGraph, CompileFindings, compile_graph
from kora.ir import export_ir
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.deployment_checks import (
    DeploymentSelection,
    check_authored_document,
    check_deployment_document,
    installation_findings,
)
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject
from kora.ir.personal_dag import (
    builtin_config,
    builtin_operation,
    dag_issue,
    list_schema,
    mapped_nodes,
    supported_dag,
)
from kora.ir.transforms import InvalidTransform, Object, transform, validate_spec
from kora.ir.vcs_ref_json import canonical_bytes
from tests.api.deployment_cases import DEFAULT_POLICY
from tests.ir.support import schema_definition

PERSONAL = DeploymentSelection("codex", UNENFORCED, personal=True)
TEAM = DeploymentSelection("codex", UNENFORCED, team_agent=True)
ALL_SELECTIONS = (
    PERSONAL,
    DeploymentSelection("claude", UNENFORCED, personal=True),
    DeploymentSelection("pi", UNENFORCED, personal=True),
    TEAM,
    DeploymentSelection("codex", UNENFORCED),
    DeploymentSelection("codex", UNENFORCED, runtime_name="docker"),
)


def _fan_out_source(options: str = "", tail: str = "", extra_models: str = "") -> str:
    extra = f", {options}" if options else ""
    models = f"\n\n{extra_models.strip()}" if extra_models else ""
    body = f"""
from pydantic import BaseModel
from kora.graph import (
    Copy,
    Export,
    Input,
    PARAMS,
    Project,
    Runtime,
    graph,
    node,
    select,
    subgraph,
)


class ItemOut(BaseModel):
    id: str{models}


@subgraph
def process() -> Export:
    step = node.transform(
        "copy",
        inputs=[Input("item", PARAMS)],
        op=Project([Copy("id", "item.id")]),
        output_schema=ItemOut,
    )
    return Export("result", step.output)


@graph(namespace="default", runtime=Runtime.LOCAL)
def batch() -> None:
    mapped = node.fan_out(
        "mapped",
        items=select(PARAMS, "items"),
        body=process,
        max_items=3,
        max_parallel=2{extra},
    )
{tail}
"""
    return body.lstrip()


def _compile_ok(tmp_path: Path, name: str, source: str) -> CompiledGraph:
    path = tmp_path / name
    path.write_text(source)
    result = compile_graph(path)
    assert isinstance(result, CompiledGraph), result
    return result


def _node_dict(document: JsonObject, name: str) -> JsonObject:
    graph = cast("JsonObject", document["graph"])
    nodes = cast("JsonObject", graph["nodes"])
    return cast("JsonObject", nodes[name])


def _builtin_spec(document: JsonObject, name: str) -> tuple[str, list[str], JsonObject]:
    config = cast("JsonObject", _node_dict(document, name)["config"])
    return builtin_operation(config)


def _output_schema(document: JsonObject, name: str) -> object:
    outputs = cast("JsonObject", _node_dict(document, name)["outputs"])
    return cast("JsonObject", outputs["output"])["schema"]


def test_default_options_omit_new_fields_and_preserve_compiled_bytes(
    tmp_path: Path,
) -> None:
    base_source = _fan_out_source('state_key="seen"')
    explicit_source = _fan_out_source(
        'state_key="seen", include_indices=False, commit_on="item_success"'
    )

    base = _compile_ok(tmp_path, "base.py", base_source)
    explicit = _compile_ok(tmp_path, "explicit.py", explicit_source)
    scatter_op, _, scatter_spec = _builtin_spec(base.document, "mapped__batch")
    collect_op, _, collect_spec = _builtin_spec(base.document, "mapped")

    assert scatter_op == "scatter"
    assert collect_op == "collect"
    assert "commit_on" not in scatter_spec
    assert "include_indices" not in collect_spec
    assert canonical_bytes(_node_dict(base.document, "mapped__batch")) == (
        canonical_bytes(_node_dict(explicit.document, "mapped__batch"))
    )
    assert canonical_bytes(_node_dict(base.document, "mapped")) == (
        canonical_bytes(_node_dict(explicit.document, "mapped"))
    )
    assert _output_schema(base.document, "mapped") == list_schema()


def test_lower_include_indices_and_run_success_commit(tmp_path: Path) -> None:
    source = _fan_out_source(
        'skip_failures=True, state_key="seen", '
        'include_indices=True, commit_on="run_success"'
    )

    compiled = _compile_ok(tmp_path, "both.py", source)
    document = GraphDocument.model_validate(compiled.document)
    _, _, scatter_spec = _builtin_spec(compiled.document, "mapped__batch")
    _, _, collect_spec = _builtin_spec(compiled.document, "mapped")
    collector = _node_dict(compiled.document, "mapped")
    collector_outputs = cast("JsonObject", collector["outputs"])
    collector_schema = cast("JsonObject", collector_outputs["output"])["schema"]

    assert scatter_spec["commit_on"] == "run_success"
    assert scatter_spec["state_key"] == "seen"
    assert collect_spec == {
        "limit": 3,
        "skip_failures": True,
        "include_indices": True,
    }
    assert collector["trigger_rule"] == "one_success"
    assert collector_schema == {
        "type": "object",
        "properties": {
            "items": {"type": "array"},
            "indices": {
                "type": "array",
                "items": {"type": "integer", "minimum": 0},
            },
        },
        "required": ["items", "indices"],
    }
    assert dag_issue(document.graph) is None
    assert supported_dag(document.graph) is True
    assert check_deployment_document(document, PERSONAL, DEFAULT_POLICY).deployable
    assert not check_deployment_document(document, TEAM, DEFAULT_POLICY).deployable


def test_select_items_and_indices_downstream_with_include_indices(
    tmp_path: Path,
) -> None:
    models = """
class Summary(BaseModel):
    items: list[ItemOut]
    indices: list[int]
"""
    tail = """
    summary = node.transform(
        "summary",
        inputs=[
            Input("items", select(mapped.output, "items")),
            Input("indices", select(mapped.output, "indices")),
        ],
        op=Project([Copy("items", "items"), Copy("indices", "indices")]),
        output_schema=Summary,
    )
"""
    source = _fan_out_source("include_indices=True", tail=tail, extra_models=models)

    compiled = _compile_ok(tmp_path, "select_indices.py", source)
    document = GraphDocument.model_validate(compiled.document)
    summary_inputs = cast(
        "JsonObject", _node_dict(compiled.document, "summary")["inputs"]
    )

    assert cast("JsonObject", summary_inputs["items"])["path"] == "items"
    assert cast("JsonObject", summary_inputs["indices"])["path"] == "indices"
    assert dag_issue(document.graph) is None
    assert check_deployment_document(document, PERSONAL, DEFAULT_POLICY).deployable


def test_branch_and_agent_can_select_indices_when_enabled(tmp_path: Path) -> None:
    source = """
from pydantic import BaseModel
from kora.graph import (
    Copy,
    Export,
    Harness,
    Input,
    PARAMS,
    Project,
    Runtime,
    branch,
    graph,
    node,
    select,
    subgraph,
)


class ItemOut(BaseModel):
    id: str


class Report(BaseModel):
    note: str


@subgraph
def process() -> Export:
    step = node.transform(
        "copy",
        inputs=[Input("item", PARAMS)],
        op=Project([Copy("id", "item.id")]),
        output_schema=ItemOut,
    )
    return Export("result", step.output)


@graph(namespace="default", runtime=Runtime.LOCAL)
def route_indices() -> None:
    mapped = node.fan_out(
        "mapped",
        items=select(PARAMS, "items"),
        body=process,
        max_items=2,
        include_indices=True,
    )
    keep = node.agent(
        "keep",
        harness=Harness.CODEX,
        prompt="Summarize positions.",
        inputs=[Input("positions", select(mapped.output, "indices"))],
        output_schema=Report,
    )
    empty = node.agent(
        "empty",
        harness=Harness.CODEX,
        prompt="Nothing matched.",
        inputs=[Input("items", select(mapped.output, "items"))],
        output_schema=Report,
    )
    branch(
        "choose",
        inputs=[Input("positions", select(mapped.output, "indices"))],
        when="size(inputs.positions) > 0",
        then=keep,
        otherwise=empty,
    )
""".lstrip()

    compiled = _compile_ok(tmp_path, "branch_indices.py", source)
    document = GraphDocument.model_validate(compiled.document)

    assert dag_issue(document.graph) is None
    assert check_deployment_document(document, PERSONAL, DEFAULT_POLICY).deployable


@pytest.mark.parametrize("options", ["", "include_indices=False"])
def test_select_indices_rejected_without_include_indices_true(
    tmp_path: Path, options: str
) -> None:
    models = """
class Positions(BaseModel):
    indices: list[int]
"""
    tail = """
    summary = node.transform(
        "summary",
        inputs=[Input("indices", select(mapped.output, "indices"))],
        op=Project([Copy("indices", "indices")]),
        output_schema=Positions,
    )
"""
    path = tmp_path / "reject_indices.py"
    path.write_text(_fan_out_source(options, tail=tail, extra_models=models))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert any(
        "Unknown field in the selected path" in error.message
        for error in result.diagnostics.errors
    )


@pytest.mark.parametrize(
    "options",
    [
        "include_indices=flag",
        "include_indices=1",
        "include_indices=0",
        'include_indices="true"',
        "include_indices=None",
        'commit_on="item_success"',
        'commit_on="run_success"',
        'state_key=None, commit_on="run_success"',
        'state_key=None, commit_on="item_success"',
        'state_key="seen", commit_on=mode',
        'state_key="seen", commit_on="other"',
        'state_key="seen", commit_on="RUN_SUCCESS"',
        'state_key="seen", commit_on=True',
        'state_key="seen", commit_on=1',
        'state_key="seen", commit_on=None',
        "unknown_option=True",
    ],
)
def test_compile_rejects_invalid_fan_out_options(tmp_path: Path, options: str) -> None:
    path = tmp_path / "invalid.py"
    path.write_text(_fan_out_source(options))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert result.diagnostics.errors


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("rank", 'items=select(PARAMS, "items"), limit=2, include_indices=True'),
        ("rank", 'items=select(PARAMS, "items"), limit=2, commit_on="run_success"'),
        (
            "state_filter",
            'items=select(PARAMS, "items"), state_key="seen", include_indices=True',
        ),
        (
            "state_filter",
            'items=select(PARAMS, "items"), state_key="seen", commit_on="run_success"',
        ),
        (
            "discover",
            'items=select(PARAMS, "items"), extensions=[".mp4"], include_indices=True',
        ),
        (
            "discover",
            'items=select(PARAMS, "items"), extensions=[".mp4"], '
            'commit_on="run_success"',
        ),
    ],
)
def test_other_list_operations_reject_fan_out_options(
    tmp_path: Path, method: str, args: str
) -> None:
    source = f"""
from kora.graph import PARAMS, Runtime, graph, node, select


@graph(namespace="default", runtime=Runtime.LOCAL)
def bad_list_op() -> None:
    out = node.{method}("op", {args})
""".lstrip()
    path = tmp_path / "bad_op.py"
    path.write_text(source)

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert result.diagnostics.errors


def test_collect_transform_outputs_indices_for_normal_empty_and_sparse() -> None:
    ports = ["batch", *(f"item{i}" for i in range(6))]
    spec: Object = {"limit": 6, "skip_failures": True, "include_indices": True}
    strict_spec: Object = {"limit": 6, "skip_failures": False, "include_indices": True}
    default_spec: Object = {"limit": 6, "skip_failures": True}
    batch: Object = {f"item{i}": {"id": f"x{i}"} for i in range(5)}
    sparse_inputs: Object = {
        "batch": batch,
        "item4": {"v": 40},
        "item1": {"v": 10},
    }
    full_inputs: Object = {
        "batch": {"item0": "a", "item1": "b"},
        "item1": {"v": 2},
        "item0": {"v": 1},
    }

    sparse_with_indices = transform("collect", spec, ports, sparse_inputs)
    sparse_without_indices = transform("collect", default_spec, ports, sparse_inputs)
    single_sparse = transform(
        "collect", spec, ports, {"batch": batch, "item3": {"v": 30}}
    )
    full_with_indices = transform("collect", strict_spec, ports, full_inputs)
    empty_strict = transform("collect", strict_spec, ports, {"batch": {}})
    empty_skip = transform("collect", spec, ports, {"batch": {}})
    empty_default = transform("collect", default_spec, ports, {"batch": {}})

    assert sparse_with_indices == {
        "items": [{"v": 10}, {"v": 40}],
        "indices": [1, 4],
    }
    assert sparse_without_indices == {"items": [{"v": 10}, {"v": 40}]}
    assert single_sparse == {"items": [{"v": 30}], "indices": [3]}
    assert full_with_indices == {
        "items": [{"v": 1}, {"v": 2}],
        "indices": [0, 1],
    }
    assert empty_strict == {"items": [], "indices": []}
    assert empty_skip == {"items": [], "indices": []}
    assert empty_default == {"items": []}


def test_collect_transform_preserves_failure_policy_with_include_indices() -> None:
    ports = ["batch", "item0", "item1", "item2"]
    skip_spec: Object = {"limit": 3, "skip_failures": True, "include_indices": True}
    strict_spec: Object = {"limit": 3, "skip_failures": False, "include_indices": True}
    batch: Object = {"item0": "a", "item1": "b", "item2": "c"}

    with pytest.raises(InvalidTransform, match="item_failure"):
        transform("collect", skip_spec, ports, {"batch": batch})
    with pytest.raises(InvalidTransform, match="item_failure"):
        transform("collect", strict_spec, ports, {"batch": batch, "item1": {"v": 1}})
    with pytest.raises(InvalidTransform, match="invalid_batch"):
        transform(
            "collect",
            skip_spec,
            ports,
            {"batch": {"item0": 0, "item1": 1, "item2": 2, "item3": 3}},
        )


def test_scatter_transform_accepts_run_success_commit_on_with_state_key() -> None:
    spec: Object = {
        "wrapper": "mapped",
        "limit": 3,
        "parallel": 2,
        "skip_failures": False,
        "key": "id",
        "state_key": "seen",
        "commit_on": "run_success",
    }

    result = transform(
        "scatter", spec, ["items"], {"items": [{"id": "a"}, {"id": "b"}]}
    )

    assert result == {"item0": {"id": "a"}, "item1": {"id": "b"}}


@pytest.mark.parametrize(
    ("op", "spec", "ports"),
    [
        (
            "scatter",
            {
                "wrapper": "mapped",
                "limit": 2,
                "parallel": 1,
                "skip_failures": False,
                "key": "id",
                "state_key": None,
                "commit_on": "run_success",
            },
            ["items"],
        ),
        (
            "scatter",
            {
                "wrapper": "mapped",
                "limit": 2,
                "parallel": 1,
                "skip_failures": False,
                "key": "id",
                "state_key": "seen",
                "commit_on": "item_success",
            },
            ["items"],
        ),
        (
            "scatter",
            {
                "wrapper": "mapped",
                "limit": 2,
                "parallel": 1,
                "skip_failures": False,
                "key": "id",
                "state_key": "seen",
                "commit_on": "other",
            },
            ["items"],
        ),
        (
            "scatter",
            {
                "wrapper": "mapped",
                "limit": 2,
                "parallel": 1,
                "skip_failures": False,
                "key": "id",
                "state_key": "seen",
                "commit_on": True,
            },
            ["items"],
        ),
        (
            "scatter",
            {
                "wrapper": "mapped",
                "limit": 2,
                "parallel": 1,
                "skip_failures": False,
                "key": "id",
                "state_key": "seen",
                "include_indices": True,
            },
            ["items"],
        ),
        (
            "collect",
            {"limit": 2, "skip_failures": False, "include_indices": False},
            ["batch", "item0", "item1"],
        ),
        (
            "collect",
            {"limit": 2, "skip_failures": False, "include_indices": 1},
            ["batch", "item0", "item1"],
        ),
        (
            "collect",
            {"limit": 2, "skip_failures": False, "include_indices": "true"},
            ["batch", "item0", "item1"],
        ),
        (
            "collect",
            {"limit": 2, "skip_failures": False, "include_indices": None},
            ["batch", "item0", "item1"],
        ),
        (
            "collect",
            {"limit": 2, "skip_failures": False, "commit_on": "run_success"},
            ["batch", "item0", "item1"],
        ),
        (
            "rank",
            {"limit": 2, "include_indices": True},
            ["items"],
        ),
        (
            "rank",
            {"limit": 2, "commit_on": "run_success"},
            ["items"],
        ),
    ],
)
def test_validate_spec_fails_closed_on_forged_fields(
    op: str, spec: Object, ports: list[str]
) -> None:
    with pytest.raises(InvalidTransform):
        validate_spec(op, spec, ports)


def _set_collector_schema(raw: JsonObject, schema: JsonObject) -> None:
    outputs = cast("JsonObject", _node_dict(raw, "mapped")["outputs"])
    cast("JsonObject", outputs["output"])["schema"] = schema


def _collector_inputs(raw: JsonObject) -> dict[str, JsonObject]:
    return cast("dict[str, JsonObject]", _node_dict(raw, "mapped")["inputs"])


def test_dag_validation_rejects_forged_collector_schema_mismatches(
    tmp_path: Path,
) -> None:
    without_indices = _compile_ok(tmp_path, "plain.py", _fan_out_source())
    with_indices = _compile_ok(
        tmp_path, "indexed.py", _fan_out_source("include_indices=True")
    )
    bad_schemas: tuple[JsonObject, ...] = (
        {"type": "object"},
        list_schema(),
        {
            "type": "object",
            "properties": {
                "items": {"type": "array"},
                "indices": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["items", "indices"],
        },
        {
            "type": "object",
            "properties": {
                "items": {"type": "array"},
                "indices": {"type": "array", "items": {"type": "integer"}},
            },
            "required": ["items", "indices"],
        },
        {
            "type": "object",
            "properties": {
                "items": {"type": "array"},
                "indices": {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 0},
                },
            },
            "required": ["items"],
        },
    )
    cases: list[JsonObject] = []
    for bad_schema in bad_schemas:
        raw = deepcopy(with_indices.document)
        _set_collector_schema(raw, bad_schema)
        cases.append(raw)

    forged_scatter = deepcopy(without_indices.document)
    _node_dict(forged_scatter, "mapped__batch")["config"] = {
        "cmd": [
            "kora-builtin",
            "scatter",
            canonical_bytes(
                {
                    "ports": ["items"],
                    "spec": {
                        "wrapper": "mapped",
                        "limit": 3,
                        "parallel": 2,
                        "skip_failures": False,
                        "key": "id",
                        "state_key": None,
                        "commit_on": "run_success",
                    },
                }
            ).decode(),
        ],
        "workspace": {"repo": "local"},
        "output_file": "report.json",
    }
    cases.append(forged_scatter)

    forged_collect_false = deepcopy(without_indices.document)
    _node_dict(forged_collect_false, "mapped")["config"] = {
        "cmd": [
            "kora-builtin",
            "collect",
            canonical_bytes(
                {
                    "ports": ["batch", "item0", "item1", "item2"],
                    "spec": {
                        "limit": 3,
                        "skip_failures": False,
                        "include_indices": False,
                    },
                }
            ).decode(),
        ],
        "workspace": {"repo": "local"},
        "output_file": "report.json",
    }
    cases.append(forged_collect_false)

    outcomes = [
        (
            dag_issue(GraphDocument.model_validate(raw).graph) is not None,
            supported_dag(GraphDocument.model_validate(raw).graph),
        )
        for raw in cases
    ]

    assert outcomes == [(True, False)] * len(cases)


def test_legacy_non_positional_collector_accepts_object_schema(tmp_path: Path) -> None:
    compiled = _compile_ok(tmp_path, "legacy_obj.py", _fan_out_source())
    raw = deepcopy(compiled.document)
    _set_collector_schema(raw, {"type": "object"})

    document = GraphDocument.model_validate(raw)

    assert export_ir(document) == raw
    assert dag_issue(document.graph) is None
    assert supported_dag(document.graph) is True
    assert check_authored_document(document).diagnostics.valid
    assert check_deployment_document(document, PERSONAL, DEFAULT_POLICY).deployable
    assert not check_deployment_document(document, TEAM, DEFAULT_POLICY).deployable


@pytest.mark.parametrize(
    ("options", "legacy_replay"),
    [
        ("", True),
        ("include_indices=True", False),
        ('state_key="seen", commit_on="run_success"', False),
        ('state_key="seen", include_indices=True, commit_on="run_success"', False),
    ],
)
def test_projected_batch_rejected_on_deployment_and_new_options(
    tmp_path: Path, options: str, legacy_replay: bool
) -> None:
    compiled = _compile_ok(tmp_path, "projected.py", _fan_out_source(options))
    raw = deepcopy(compiled.document)
    _collector_inputs(raw)["batch"]["path"] = "item0"
    document = GraphDocument.model_validate(raw)

    strict_issue = dag_issue(document.graph)
    strict_supported = supported_dag(document.graph)
    authored = check_authored_document(document)
    deployed = [
        check_deployment_document(document, selection, DEFAULT_POLICY).deployable
        for selection in ALL_SELECTIONS
    ]
    strict_install = [
        installation_findings(document, selection).valid for selection in ALL_SELECTIONS
    ]
    replay_issue = dag_issue(document.graph, recorded_routes=True)
    replay_supported = supported_dag(document.graph, recorded_routes=True)
    recorded = supported_dag(document.graph, recorded_batches=True)
    replay_install = [
        installation_findings(document, selection, recorded_routes=True).valid
        for selection in ALL_SELECTIONS
    ]

    assert strict_issue is not None
    assert strict_supported is False
    assert not authored.diagnostics.valid
    assert deployed == [False] * len(ALL_SELECTIONS)
    assert strict_install == [False] * len(ALL_SELECTIONS)
    assert (replay_issue is None) is legacy_replay
    assert replay_supported is legacy_replay
    assert recorded is legacy_replay
    if legacy_replay:
        assert mapped_nodes(document.graph) == {
            "mapped__item0": "mapped",
            "mapped__item1": "mapped",
            "mapped__item2": "mapped",
        }
        assert replay_install == [True, True, True, False, False, False]
    else:
        with pytest.raises(InvalidTransform):
            mapped_nodes(document.graph)
        assert replay_install == [False] * len(ALL_SELECTIONS)


@pytest.mark.parametrize(
    ("options", "port", "field", "value", "legacy_replay"),
    [
        ("include_indices=True", "batch", "optional", True, False),
        ('state_key="seen", commit_on="run_success"', "batch", "optional", True, False),
        ("", "batch", "optional", True, True),
        ("include_indices=True", "batch", "output", "result", False),
        ("", "batch", "output", "result", False),
        ("", "batch", "output", None, False),
        ("", "batch", "type", "CommandResult", False),
        ("include_indices=True", "item0", "optional", False, False),
        ("include_indices=True", "item0", "path", "id", False),
        ("include_indices=True", "item0", "output", "result", False),
    ],
)
def test_forged_collector_batch_and_slot_bindings_fail_closed(
    tmp_path: Path,
    options: str,
    port: str,
    field: str,
    value: object,
    legacy_replay: bool,
) -> None:
    compiled = _compile_ok(tmp_path, "forged_binding.py", _fan_out_source(options))
    raw = deepcopy(compiled.document)
    ref = _collector_inputs(raw)[port]
    if value is None:
        ref.pop(field, None)
    else:
        ref[field] = cast("JsonObject", value)
    document = GraphDocument.model_validate(raw)

    strict_issue = dag_issue(document.graph)
    replay_issue = dag_issue(document.graph, recorded_routes=True)
    deployed = check_deployment_document(document, PERSONAL, DEFAULT_POLICY).deployable

    assert strict_issue is not None
    assert deployed is False
    assert (replay_issue is None) is legacy_replay


def test_existing_serialized_fan_out_ir_remains_accepted(tmp_path: Path) -> None:
    compiled = _compile_ok(tmp_path, "legacy.py", _fan_out_source('state_key="seen"'))
    raw = deepcopy(compiled.document)
    _node_dict(raw, "mapped__batch")["config"] = builtin_config(
        "scatter",
        ["items"],
        {
            "wrapper": "mapped",
            "limit": 3,
            "parallel": 2,
            "skip_failures": False,
            "key": "id",
            "state_key": "seen",
        },
    )
    _node_dict(raw, "mapped")["config"] = builtin_config(
        "collect",
        ["batch", "item0", "item1", "item2"],
        {"limit": 3, "skip_failures": False},
    )

    document = GraphDocument.model_validate(raw)

    assert dag_issue(document.graph) is None
    assert supported_dag(document.graph) is True
    assert check_deployment_document(document, PERSONAL, DEFAULT_POLICY).deployable


def _combined_expansion_source(
    fan_out_limits: tuple[int, ...],
    bodies: tuple[tuple[str, int, bool], ...],
) -> str:
    body_blocks = [
        f"""
@subgraph
def {name}_body() -> Export:
    seed = node.transform(
        "seed",
        inputs=[Input("data", PARAMS)],
        op=Project([Copy("id", "data.id")]),
        output_schema=ItemOut,{" attempt_invariant=True," if invariant else ""}
    )
    accept = node.transform(
        "accept",
        inputs=[Input("seed", seed.output)],
        op=Project([Copy("id", "seed.id")]),
        output_schema=ItemOut,
    )
    branch(
        "gate",
        inputs=[Input("seed", seed.output)],
        when='inputs.seed.id != ""',
        then=accept,
        otherwise=FAIL_ATTEMPT,
    )
    return Export("result", accept.output)
"""
        for name, _, invariant in bodies
    ]
    fan_lines = "\n".join(
        f"""
@subgraph
def map_{idx}() -> Export:
    step = node.transform(
        "copy",
        inputs=[Input("item", PARAMS)],
        op=Project([Copy("id", "item.id")]),
        output_schema=ItemOut,
    )
    return Export("result", step.output)
"""
        for idx in range(len(fan_out_limits))
    )
    graph_lines = [
        f'    fan_{idx} = node.fan_out("fan_{idx}", items=select(PARAMS, "items"), '
        f"body=map_{idx}, max_items={limit})"
        for idx, limit in enumerate(fan_out_limits)
    ] + [
        f'    sub_{name} = node.subgraph("sub_{name}", '
        f"body={name}_body, max_attempts={attempts})"
        for name, attempts, _ in bodies
    ]
    return (
        """
from pydantic import BaseModel
from kora.graph import (
    Copy,
    Export,
    FAIL_ATTEMPT,
    Input,
    PARAMS,
    Project,
    Runtime,
    branch,
    graph,
    node,
    select,
    subgraph,
)


class ItemOut(BaseModel):
    id: str
"""
        + fan_lines
        + "".join(body_blocks)
        + '\n@graph(namespace="default", runtime=Runtime.LOCAL)\n'
        + "def combined() -> None:\n"
        + "\n".join(graph_lines)
        + "\n"
    ).lstrip()


@pytest.mark.parametrize(
    ("fan_out_limits", "bodies", "accepted"),
    [
        ((50, 50, 50), (("one", 2, False),), False),
        ((50, 50, 50), (("one", 2, True),), True),
        ((64, 64, 12), (("first", 3, False), ("second", 2, False)), False),
        ((64, 64, 12), (("first", 3, False), ("second", 2, True)), True),
    ],
)
def test_combined_fan_out_and_subgraph_expansion_bound(
    tmp_path: Path,
    fan_out_limits: tuple[int, ...],
    bodies: tuple[tuple[str, int, bool], ...],
    accepted: bool,
) -> None:
    path = tmp_path / "combined.py"
    path.write_text(_combined_expansion_source(fan_out_limits, bodies))

    result = compile_graph(path)

    if accepted:
        assert isinstance(result, CompiledGraph), result
        document = GraphDocument.model_validate(result.document)
        assert dag_issue(document.graph) is None
        assert supported_dag(document.graph) is True
        assert check_deployment_document(document, PERSONAL, DEFAULT_POLICY).deployable
    else:
        assert isinstance(result, CompileFindings)
        assert any("162" in error.message for error in result.diagnostics.errors)


def test_supplied_ir_enforces_combined_expansion_and_applicable_invariants(
    tmp_path: Path,
) -> None:
    compiled = _compile_ok(
        tmp_path,
        "at_limit.py",
        _combined_expansion_source((50, 50, 50), (("one", 2, True),)),
    )
    dropped = deepcopy(compiled.document)
    subgraphs = cast(
        "dict[str, JsonObject]", cast("JsonObject", dropped["graph"])["subgraphs"]
    )
    body_nodes = cast("dict[str, JsonObject]", subgraphs["one_body"]["nodes"])
    body_nodes["seed"].pop("attempt_invariant")
    forged_branch_invariant = deepcopy(dropped)
    forged_nodes = cast(
        "dict[str, JsonObject]",
        cast(
            "dict[str, JsonObject]",
            cast("JsonObject", forged_branch_invariant["graph"])["subgraphs"],
        )["one_body"]["nodes"],
    )
    forged_nodes["gate"]["attempt_invariant"] = True

    dropped_doc = GraphDocument.model_validate(dropped)
    forged_doc = GraphDocument.model_validate(forged_branch_invariant)

    assert dag_issue(dropped_doc.graph) is not None
    assert supported_dag(dropped_doc.graph) is False
    assert supported_dag(dropped_doc.graph, recorded_batches=True)
    assert not supported_dag(forged_doc.graph, recorded_batches=True)
    assert not check_authored_document(dropped_doc).diagnostics.valid
    assert not check_deployment_document(
        dropped_doc, PERSONAL, DEFAULT_POLICY
    ).deployable
    assert dag_issue(forged_doc.graph) is not None
    assert not check_deployment_document(
        forged_doc, PERSONAL, DEFAULT_POLICY
    ).deployable


def test_fan_out_config_schema_declares_optional_fields_and_dependency() -> None:
    definition = cast("dict[str, object]", schema_definition("FanOutConfig"))
    properties = cast("dict[str, dict[str, object]]", definition["properties"])

    assert properties["include_indices"] == {
        "title": "Include Indices",
        "type": "boolean",
    }
    assert properties["commit_on"] == {
        "enum": ["item_success", "run_success"],
        "title": "Commit On",
        "type": "string",
    }
    assert definition["dependentRequired"] == {"commit_on": ["state_key"]}
