from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, cast
from uuid import UUID

import pytest
from pydantic import BaseModel, ConfigDict, Field

from kora.engine.graph_version_identity import (
    GraphVersionIdentityLimits,
    prepare_graph_version_identity,
)
from kora.errors import PydanticSchemaError
from kora.graph import (
    CompiledGraph,
    CompileFindings,
    compile_graph,
    lower_pydantic_schema,
)
from kora.ir.contracts import SCHEMA_DIALECT
from kora.ir.document import GraphDocument
from kora.ir.export import export_ir
from kora.ir.json import JsonObject
from kora.ir.standard_schema_policy import SchemaDomain
from kora.ir.standard_schema_validation import validate_standard_schema
from tests.cli.test_compile_command import compile_json
from tests.engine.graph_output_cases import child
from tests.ir.standard_schema_cases import binding, source

LIMITS = GraphVersionIdentityLimits(max_encoded_bytes=65_536, max_hash_bytes=262_144)


class GroupModel(BaseModel):
    topic: Literal["delivery", "billing"]
    message_ids: list[str] = Field(min_length=1, description="Matched IDs")


class ReportModel(BaseModel):
    groups: list[GroupModel] = Field(min_length=1, max_length=2)
    note: str | None = None
    retries: int | None = Field(default=None, ge=0, le=5)
    approved: bool = False
    score: float = Field(ge=0.0, le=1.0)
    version: Literal["v1"] = "v1"


class SelfRecursive(BaseModel):
    name: str
    child: SelfRecursive | None = None


class MutualA(BaseModel):
    b: MutualB | None = None


class MutualB(BaseModel):
    a: MutualA | None = None


MutualA.model_rebuild()
MutualB.model_rebuild()


class OrderFirst(BaseModel):
    alpha: str
    beta: int = Field(ge=1)


class OrderSecond(BaseModel):
    beta: int = Field(ge=1)
    alpha: str


class StrictClosed(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: str = Field(title="Explicit Title", min_length=1, max_length=20)


class OpenExtra(BaseModel):
    model_config = ConfigDict(extra="allow")
    value: str


class ChildWithDescription(BaseModel):
    label: str


class ParentWithRefDescription(BaseModel):
    item: ChildWithDescription = Field(description="Selected item")


def expected_report_schema(*, include_dialect: bool = False) -> JsonObject:
    schema: JsonObject = {
        "additionalProperties": False,
        "properties": {
            "approved": {"default": False, "type": "boolean"},
            "groups": {
                "items": {
                    "additionalProperties": False,
                    "properties": {
                        "message_ids": {
                            "description": "Matched IDs",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "type": "array",
                        },
                        "topic": {
                            "enum": ["delivery", "billing"],
                            "type": "string",
                        },
                    },
                    "required": ["message_ids", "topic"],
                    "type": "object",
                },
                "maxItems": 2,
                "minItems": 1,
                "type": "array",
            },
            "note": {
                "anyOf": [{"type": "string"}, {"type": "null"}],
                "default": None,
            },
            "retries": {
                "anyOf": [
                    {"maximum": 5, "minimum": 0, "type": "integer"},
                    {"type": "null"},
                ],
                "default": None,
            },
            "score": {"maximum": 1.0, "minimum": 0.0, "type": "number"},
            "version": {"const": "v1", "default": "v1", "type": "string"},
        },
        "required": ["groups", "score"],
        "type": "object",
    }
    if include_dialect:
        return {"$schema": SCHEMA_DIALECT, **schema}
    return schema


def execution_ir(document: GraphDocument) -> JsonObject:
    payload = export_ir(document)
    meta = payload.get("meta")
    if isinstance(meta, dict):
        meta.pop("source_digest", None)
    body = child(payload, "graph")
    body.pop("source", None)
    for node in child(body, "nodes").values():
        if isinstance(node, dict):
            node.pop("source", None)
    return payload


def test_lower_pydantic_schema_matches_dict_and_ir_digest() -> None:
    expected = expected_report_schema(include_dialect=True)
    contract: JsonObject = {"runtime": "local"}

    lowered = lower_pydantic_schema(ReportModel, include_dialect=True)
    left = prepare_graph_version_identity(
        {"output_schema": lowered}, contract, limits=LIMITS
    )
    right = prepare_graph_version_identity(
        {"output_schema": expected}, contract, limits=LIMITS
    )

    assert json.dumps(lowered) == json.dumps(expected)
    assert left.digests.ir_digest == right.digests.ir_digest


def test_lower_pydantic_schema_is_independent_of_field_order() -> None:
    first = lower_pydantic_schema(OrderFirst)

    second = lower_pydantic_schema(OrderSecond)

    assert json.dumps(first) == json.dumps(second)
    assert list(first) == ["additionalProperties", "properties", "required", "type"]
    assert first["required"] == ["alpha", "beta"]


def test_lower_pydantic_schema_preserves_explicit_title_and_ref_description() -> None:
    titled = lower_pydantic_schema(StrictClosed)

    described = lower_pydantic_schema(ParentWithRefDescription)

    assert titled == {
        "additionalProperties": False,
        "properties": {
            "value": {
                "maxLength": 20,
                "minLength": 1,
                "title": "Explicit Title",
                "type": "string",
            }
        },
        "required": ["value"],
        "type": "object",
    }
    assert described == {
        "additionalProperties": False,
        "properties": {
            "item": {
                "additionalProperties": False,
                "description": "Selected item",
                "properties": {"label": {"type": "string"}},
                "required": ["label"],
                "type": "object",
            }
        },
        "required": ["item"],
        "type": "object",
    }


@pytest.mark.parametrize(
    "candidate",
    [
        SelfRecursive,
        MutualA,
        OpenExtra,
        BaseModel,
        StrictClosed(value="hello"),
        dict,
        str,
        "not a model",
        42,
    ],
)
def test_lower_pydantic_schema_refuses_invalid_models_and_instances(
    candidate: object,
) -> None:
    invalid = cast(type[BaseModel], candidate)

    with pytest.raises(PydanticSchemaError):
        lower_pydantic_schema(invalid)


@pytest.mark.parametrize(
    "annotation",
    [
        Any,
        dict,
        dict[str, int],
        datetime,
        Decimal,
        UUID,
        bytes,
        Path,
        set[str],
        tuple[int, str],
        int | str,
        list,
    ],
)
def test_lower_pydantic_schema_refuses_unsupported_types(annotation: object) -> None:
    model = type("BadModel", (BaseModel,), {"__annotations__": {"field": annotation}})

    with pytest.raises(PydanticSchemaError):
        lower_pydantic_schema(model)


def test_lower_pydantic_schema_refuses_pattern_and_aliases() -> None:
    class PatternModel(BaseModel):
        code: str = Field(pattern="^[a-z]+$")

    class AliasModel(BaseModel):
        name: str = Field(alias="other")

    class FactoryModel(BaseModel):
        items: list[str] = Field(default_factory=list)

    for model in (PatternModel, AliasModel, FactoryModel):
        with pytest.raises(PydanticSchemaError):
            lower_pydantic_schema(model)


@pytest.mark.asyncio
async def test_compile_pydantic_graph_matches_schema_ir_digest(tmp_path: Path) -> None:
    model_path = tmp_path / "model_graph.py"
    schema_path = tmp_path / "schema_graph.py"
    model_path.write_text(
        """from typing import Literal

from pydantic import BaseModel, Field

from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node


class QueryParams(BaseModel):
    query: str = Field(min_length=1, description="Search query")


class Group(BaseModel):
    topic: Literal["delivery", "billing"]
    ids: list[str] = Field(min_length=1)


class Report(BaseModel):
    groups: list[Group] = Field(min_length=1, max_length=2)


@graph(namespace="default", runtime=Runtime.LOCAL, params=QueryParams)
def feedback() -> None:
    _classify = node.agent(
        "triage",
        harness=Harness.CODEX,
        prompt="Classify each customer message.",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Report,
    )
"""
    )
    schema_path.write_text(
        f"""from kora.graph import (
    PARAMS,
    Harness,
    Input,
    JsonType,
    Property,
    Runtime,
    Schema,
    StructuredOutput,
    graph,
    node,
)


@graph(
    namespace="default",
    runtime=Runtime.LOCAL,
    params=Schema(
        additional_properties=False,
        properties=[
            Property(
                "query",
                Schema(
                    description="Search query",
                    min_length=1,
                    type=JsonType.STRING,
                ),
            ),
        ],
        required=["query"],
        type=JsonType.OBJECT,
    ),
)
def feedback() -> None:
    _classify = node.agent(
        "triage",
        harness=Harness.CODEX,
        prompt="Classify each customer message.",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Schema(
            schema="{SCHEMA_DIALECT}",
            additional_properties=False,
            properties=[
                Property(
                    "groups",
                    Schema(
                        items=Schema(
                            additional_properties=False,
                            properties=[
                                Property(
                                    "ids",
                                    Schema(
                                        items=Schema(type=JsonType.STRING),
                                        min_items=1,
                                        type=JsonType.ARRAY,
                                    ),
                                ),
                                Property(
                                    "topic",
                                    Schema(
                                        enum=["delivery", "billing"],
                                        type=JsonType.STRING,
                                    ),
                                ),
                            ],
                            required=["ids", "topic"],
                            type=JsonType.OBJECT,
                        ),
                        max_items=2,
                        min_items=1,
                        type=JsonType.ARRAY,
                    ),
                ),
            ],
            required=["groups"],
            type=JsonType.OBJECT,
        ),
    )
"""
    )

    from_model = await compile_json(model_path)
    from_schema = await compile_json(schema_path)

    assert from_model.code == 0, from_model.stderr.decode()
    assert from_schema.code == 0, from_schema.stderr.decode()
    model_doc = GraphDocument.model_validate_json(from_model.stdout)
    schema_doc = GraphDocument.model_validate_json(from_schema.stdout)
    model_ir = execution_ir(model_doc)
    schema_ir = execution_ir(schema_doc)
    model_digest = prepare_graph_version_identity(model_ir, {}, limits=LIMITS).digests
    schema_digest = prepare_graph_version_identity(schema_ir, {}, limits=LIMITS).digests
    assert model_ir == schema_ir
    assert model_digest.ir_digest == schema_digest.ir_digest
    output_schema = child(
        model_ir, "graph", "nodes", "triage", "config", "output_schema"
    )
    assert (
        validate_standard_schema(
            {"groups": [{"topic": "delivery", "ids": ["M1"]}]},
            source(output_schema),
            SchemaDomain.OUTPUT,
            binding(),
        ).outcome
        == "valid"
    )
    assert (
        validate_standard_schema(
            {"groups": [{"topic": "delivery", "ids": ["M1"], "extra": 1}]},
            source(output_schema),
            SchemaDomain.OUTPUT,
            binding(),
        ).outcome
        == "invalid"
    )


@pytest.mark.parametrize(
    "snippet",
    [
        """from typing import Optional
from pydantic import BaseModel
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class Node(BaseModel):
    child: Optional["Node"] = None

@graph(namespace="default", runtime=Runtime.LOCAL)
def bad() -> None:
    _a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="p",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Node,
    )
""",
        """from typing import Optional
from pydantic import BaseModel
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class A(BaseModel):
    b: Optional["B"] = None

class B(BaseModel):
    a: Optional["A"] = None

@graph(namespace="default", runtime=Runtime.LOCAL)
def bad() -> None:
    _a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="p",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=A,
    )
""",
        """from typing import Any
from pydantic import BaseModel
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class Bad(BaseModel):
    value: Any

@graph(namespace="default", runtime=Runtime.LOCAL)
def bad() -> None:
    _a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="p",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Bad,
    )
""",
        """from pydantic import BaseModel
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class Bad(BaseModel):
    value: dict[str, str]

@graph(namespace="default", runtime=Runtime.LOCAL)
def bad() -> None:
    _a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="p",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Bad,
    )
""",
        """from pydantic import BaseModel, Field
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class Bad(BaseModel):
    value: str = Field(pattern="^[a-z]+$")

@graph(namespace="default", runtime=Runtime.LOCAL)
def bad() -> None:
    _a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="p",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Bad,
    )
""",
        """from pydantic import BaseModel, ConfigDict
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class Bad(BaseModel):
    model_config = ConfigDict(extra="allow")
    value: str

@graph(namespace="default", runtime=Runtime.LOCAL)
def bad() -> None:
    _a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="p",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Bad,
    )
""",
        """from pydantic import BaseModel
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class Out(BaseModel):
    value: str

@graph(namespace="default", runtime=Runtime.LOCAL)
def bad() -> None:
    _a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="p",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Out(value="x"),
    )
""",
        """from pydantic import BaseModel, Field
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class Bad(BaseModel):
    count: int = Field(min_length=1)

@graph(namespace="default", runtime=Runtime.LOCAL)
def bad() -> None:
    _a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="p",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Bad,
    )
""",
    ],
    ids=[
        "self-recursion",
        "mutual-recursion",
        "any-type",
        "untyped-dict",
        "pattern-keyword",
        "extra-allow",
        "model-instance",
        "mismatched-constraint",
    ],
)
def test_compile_refuses_unsupported_pydantic_graphs(
    tmp_path: Path, snippet: str
) -> None:
    path = tmp_path / "graph.py"
    path.write_text(snippet)

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert result.diagnostics.errors
    assert all(error.code == "DSL016" for error in result.diagnostics.errors)


def test_compile_pydantic_model_class_is_never_executed(tmp_path: Path) -> None:
    marker = tmp_path / "marker"
    path = tmp_path / "graph.py"
    path.write_text(
        f"""from pydantic import BaseModel
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class SideEffect(BaseModel):
    value: str = open("{marker}", "w")

@graph(namespace="default", runtime=Runtime.LOCAL)
def bad() -> None:
    _a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="p",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=SideEffect,
    )
"""
    )

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert not marker.exists()


def test_compile_pydantic_union_and_optional_field_constraints(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    path.write_text(
        """from typing import Literal, Optional
from pydantic import BaseModel, Field
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class Out(BaseModel):
    tag: Optional[Literal["a", "b"]] = Field(default=None, description="Tag")
    items: list[int | None] = Field(min_length=1, max_length=3)

@graph(namespace="default", runtime=Runtime.LOCAL)
def ok() -> None:
    _a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="p",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Out,
    )
"""
    )

    result = compile_graph(path)

    assert isinstance(result, CompiledGraph)
    output_schema = child(
        result.document, "graph", "nodes", "a", "config", "output_schema"
    )
    assert output_schema == {
        "$schema": SCHEMA_DIALECT,
        "additionalProperties": False,
        "properties": {
            "items": {
                "items": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
                "maxItems": 3,
                "minItems": 1,
                "type": "array",
            },
            "tag": {
                "anyOf": [
                    {"enum": ["a", "b"], "type": "string"},
                    {"type": "null"},
                ],
                "default": None,
                "description": "Tag",
            },
        },
        "required": ["items"],
        "type": "object",
    }


def test_lower_pydantic_schema_refuses_depth_exceedance_for_nested_lists() -> None:
    deep_type: Any = str | None
    for _ in range(14):
        deep_type = list[deep_type]
    model = type("TooDeep", (BaseModel,), {"__annotations__": {"value": deep_type}})

    with pytest.raises(PydanticSchemaError, match="nesting depth"):
        lower_pydantic_schema(model)


def test_compile_refuses_depth_exceedance_in_ast_mode(tmp_path: Path) -> None:
    nested = "str | None"
    for _ in range(14):
        nested = f"list[{nested}]"
    path = tmp_path / "graph.py"
    path.write_text(
        f"""from pydantic import BaseModel
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class TooDeep(BaseModel):
    value: {nested}

@graph(namespace="default", runtime=Runtime.LOCAL)
def bad() -> None:
    _a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="p",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=TooDeep,
    )
"""
    )

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert [error.code for error in result.diagnostics.errors] == ["DSL016"]
    assert "nesting depth" in result.diagnostics.errors[0].message


def test_lower_pydantic_schema_refuses_diamond_dag_expansion() -> None:
    class Leaf(BaseModel):
        value: str

    current: type[BaseModel] = Leaf
    for level in range(4):
        fields = {f"f{idx}": current for idx in range(8)}
        current = type(f"Level{level}", (BaseModel,), {"__annotations__": fields})

    with pytest.raises(PydanticSchemaError, match="expanded node limit"):
        lower_pydantic_schema(current)


def test_compile_refuses_diamond_dag_expansion_in_ast_mode(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    path.write_text(
        """from pydantic import BaseModel
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class L0(BaseModel):
    v: str

class L1(BaseModel):
    a: L0
    b: L0
    c: L0
    d: L0
    e: L0
    f: L0
    g: L0
    h: L0

class L2(BaseModel):
    a: L1
    b: L1
    c: L1
    d: L1
    e: L1
    f: L1
    g: L1
    h: L1

class L3(BaseModel):
    a: L2
    b: L2
    c: L2
    d: L2
    e: L2
    f: L2
    g: L2
    h: L2

class Root(BaseModel):
    a: L3
    b: L3
    c: L3
    d: L3
    e: L3
    f: L3
    g: L3
    h: L3

@graph(namespace="default", runtime=Runtime.LOCAL)
def bad() -> None:
    _a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="p",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Root,
    )
"""
    )

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert [error.code for error in result.diagnostics.errors] == ["DSL016"]
    assert "expanded node limit" in result.diagnostics.errors[0].message


def test_lower_pydantic_schema_refuses_unsupported_model_config_and_field_options() -> (
    None
):
    class ExtraConfigModel(BaseModel):
        model_config = ConfigDict(json_schema_extra={"x-custom": True})
        value: str

    class TitledConfigModel(BaseModel):
        model_config = ConfigDict(title="CustomRoot")
        value: str

    class AliasGeneratorModel(BaseModel):
        model_config = ConfigDict(alias_generator=str.upper)
        value: str

    class ExtraFieldModel(BaseModel):
        value: str = Field(json_schema_extra={"x-custom": True})

    class ExamplesFieldModel(BaseModel):
        value: str = Field(examples=["a"])

    class ExcludeFieldModel(BaseModel):
        value: str = Field(exclude=True)

    class NestedOpen(BaseModel):
        model_config = ConfigDict(extra="allow")
        x: str

    class OuterWithNestedOpen(BaseModel):
        inner: NestedOpen

    for model in (
        ExtraConfigModel,
        TitledConfigModel,
        AliasGeneratorModel,
        ExtraFieldModel,
        ExamplesFieldModel,
        ExcludeFieldModel,
        OuterWithNestedOpen,
    ):
        with pytest.raises(PydanticSchemaError):
            lower_pydantic_schema(model)


def test_lower_pydantic_schema_refuses_duplicate_nested_model_names() -> None:
    first_item = type("Item", (BaseModel,), {"__annotations__": {"a": str}})
    second_item = type("Item", (BaseModel,), {"__annotations__": {"b": int}})

    class Container(BaseModel):
        first: first_item
        second: second_item

    with pytest.raises(PydanticSchemaError, match="distinct class names"):
        lower_pydantic_schema(Container)


@pytest.mark.parametrize("bad_default", [float("nan"), float("inf"), float("-inf")])
def test_lower_pydantic_schema_refuses_non_finite_float_defaults(
    bad_default: float,
) -> None:
    class NonFinite(BaseModel):
        score: float = bad_default

    with pytest.raises(PydanticSchemaError, match="finite JSON scalar"):
        lower_pydantic_schema(NonFinite)


def test_lower_pydantic_schema_refuses_nul_strings() -> None:
    class BadDescription(BaseModel):
        value: str = Field(description="bad\x00text")

    class BadLiteral(BaseModel):
        tag: Literal["ok", "bad\x00text"]

    for model in (BadDescription, BadLiteral):
        with pytest.raises(PydanticSchemaError, match="invalid IR text"):
            lower_pydantic_schema(model)


@pytest.mark.parametrize(
    "snippet",
    [
        """from pydantic import BaseModel
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class Bad(BaseModel):
    _secret: str

@graph(namespace="default", runtime=Runtime.LOCAL)
def bad() -> None:
    _a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="p",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Bad,
    )
""",
        """from pydantic import BaseModel, Field
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class Bad(BaseModel):
    value: str = Field(json_schema_extra={"x-custom": True})

@graph(namespace="default", runtime=Runtime.LOCAL)
def bad() -> None:
    _a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="p",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Bad,
    )
""",
        """from pydantic import BaseModel, Field
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class Bad(BaseModel):
    value: str = Field(examples=["a"])

@graph(namespace="default", runtime=Runtime.LOCAL)
def bad() -> None:
    _a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="p",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Bad,
    )
""",
        """from pydantic import BaseModel, Field
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class Bad(BaseModel):
    value: str = Field(exclude=True)

@graph(namespace="default", runtime=Runtime.LOCAL)
def bad() -> None:
    _a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="p",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Bad,
    )
""",
        """from pydantic import BaseModel
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class Bad(BaseModel):
    score: float = 1e309

@graph(namespace="default", runtime=Runtime.LOCAL)
def bad() -> None:
    _a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="p",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Bad,
    )
""",
        """from typing import Any
from pydantic import BaseModel
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class BadParams(BaseModel):
    value: Any

class GoodOut(BaseModel):
    value: str

@graph(namespace="default", runtime=Runtime.LOCAL, params=BadParams)
def bad() -> None:
    _a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="p",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=GoodOut,
    )
""",
        """from pydantic import BaseModel
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class GoodParams(BaseModel):
    value: str

class GoodOut(BaseModel):
    value: str

@graph(namespace="default", runtime=Runtime.LOCAL, params=GoodParams(value="x"))
def bad() -> None:
    _a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="p",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=GoodOut,
    )
""",
        """from pydantic import BaseModel, ConfigDict
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class Inner(BaseModel):
    model_config = ConfigDict(extra="allow")
    value: str

class Outer(BaseModel):
    inner: Inner

@graph(namespace="default", runtime=Runtime.LOCAL)
def bad() -> None:
    _a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="p",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Outer,
    )
""",
        """from pydantic import BaseModel, Field
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class Bad(BaseModel):
    value: str = Field(description="{{ data }}")

@graph(namespace="default", runtime=Runtime.LOCAL)
def bad() -> None:
    _a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="p",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Bad,
    )
""",
        """from typing import Literal
from pydantic import BaseModel
from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node

class Bad(BaseModel):
    tag: Literal["{{ data }}"]

@graph(namespace="default", runtime=Runtime.LOCAL)
def bad() -> None:
    _a = node.agent(
        "a",
        harness=Harness.CODEX,
        prompt="p",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Bad,
    )
""",
    ],
    ids=[
        "private-field",
        "field-json-schema-extra",
        "field-examples",
        "field-exclude",
        "non-finite-float",
        "params-invalid-model",
        "params-model-instance",
        "nested-extra-allow",
        "description-placeholder",
        "literal-placeholder",
    ],
)
def test_compile_refuses_additional_invalid_pydantic_graphs(
    tmp_path: Path, snippet: str
) -> None:
    path = tmp_path / "graph.py"
    path.write_text(snippet)

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert result.diagnostics.errors
    assert all(error.code == "DSL016" for error in result.diagnostics.errors)


def field_source(tmp_path: Path, *fields: str) -> Path:
    path = tmp_path / "graph.py"
    path.write_text(
        "from pydantic import BaseModel, Field\n"
        "from kora.graph import PARAMS, Harness, Input, Runtime, "
        "StructuredOutput, graph, node\n\n"
        "class Params(BaseModel):\n"
        + "".join(f"    {field}\n" for field in fields)
        + '@graph(namespace="default", runtime=Runtime.LOCAL, params=Params)\n'
        "def feedback() -> None:\n"
        '    _a = node.agent("a", harness=Harness.CODEX, prompt="p",'
        ' inputs=[Input("data", PARAMS)],'
        ' outputs=[StructuredOutput("summary")], output_schema=Params)\n'
    )
    return path


@pytest.mark.parametrize(
    ("field", "message"),
    [
        ('query: str = Field(..., default="x")', "Specify Field default once."),
        ("query: str = Field(..., default=...)", "Specify Field default once."),
        ("model_dump: str", "protected BaseModel"),
        ("model_validate_json: int", "protected BaseModel"),
        ("count: int = Field(gt=0.5)", "whole number"),
        ("count: int | None = Field(multiple_of=1.5)", "whole number"),
        ("count: int = Field(lt=1e25)", "whole number"),
        (f"count: int | None = Field(ge={-float(2**63)})", "whole number"),
        pytest.param(
            f"score: float = Field(gt={2**1100})", "float range", id="float-overflow"
        ),
        (f"query: str = Field(min_length={2**64})", "length"),
        (f"items: list[str] | None = Field(max_length={2**64})", "length"),
    ],
)
def test_compile_rejects_invalid_pydantic_field_declarations(
    tmp_path: Path, field: str, message: str
) -> None:
    path = field_source(tmp_path, field)

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    (error,) = result.diagnostics.errors
    assert error.code == "DSL016"
    assert error.location is not None
    assert error.location.line == 5
    assert message in error.message


def test_compile_accepts_independent_defaults_and_numeric_constraints(
    tmp_path: Path,
) -> None:
    path = field_source(
        tmp_path,
        "count: int = Field(..., ge=1.0)",
        "score: float = Field(default=..., gt=0.25)",
        'model_dump_status: str = Field(default="ready")',
    )

    result = compile_graph(path)

    assert isinstance(result, CompiledGraph)
    schema = child(result.document, "graph", "nodes", "a", "config", "output_schema")
    assert schema["required"] == ["count", "score"]
    assert schema["properties"] == {
        "count": {"type": "integer", "minimum": 1.0},
        "score": {"type": "number", "exclusiveMinimum": 0.25},
        "model_dump_status": {"type": "string", "default": "ready"},
    }


def test_compile_preserves_supported_large_pydantic_constraints(
    tmp_path: Path,
) -> None:
    path = field_source(
        tmp_path,
        f"count: int = Field(ge={-(2**63)}, lt={2**128})",
        "score: float = Field(gt=1e25)",
        f"items: list[str] = Field(max_length={2**64 - 1})",
    )

    result = compile_graph(path)

    assert isinstance(result, CompiledGraph)
    properties = child(result.document, "graph", "params", "properties")
    assert child(properties, "count")["minimum"] == -(2**63)
    assert child(properties, "count")["exclusiveMaximum"] == 2**128
    assert child(properties, "score")["exclusiveMinimum"] == 1e25
    assert child(properties, "items")["maxItems"] == 2**64 - 1


def test_integer_bounds_survive_json_spelling_in_both_lowerings(tmp_path: Path) -> None:
    limit = 1_797_897_600_000_000_256

    class Bounds(BaseModel):
        type: int = Field(ge=1.0, le=float(limit))
        minimum: int | None = Field(ge=-float(limit))
        score: float = Field(le=float(limit))

    path = field_source(
        tmp_path,
        f"type: int = Field(ge=1.0, le={limit}.0)",
        f"minimum: int | None = Field(ge=-{limit}.0)",
        f"score: float = Field(le={limit}.0)",
    )
    at_limit = {"type": limit, "minimum": -limit, "score": 1.0}
    domain = SchemaDomain.PARAMETERS
    profile = binding(domain)

    result = compile_graph(path)
    runtime = lower_pydantic_schema(Bounds)
    outcomes = [
        validate_standard_schema(value, source(runtime), domain, profile).outcome
        for value in (
            at_limit,
            at_limit | {"type": limit + 1},
            at_limit | {"minimum": -limit - 1},
        )
    ]

    assert isinstance(result, CompiledGraph)
    assert json.dumps(child(result.document, "graph", "params")) == json.dumps(runtime)
    assert outcomes == ["valid", "invalid", "invalid"]
    assert json.dumps(runtime["properties"]) == json.dumps(
        {
            "minimum": {
                "anyOf": [{"minimum": -limit, "type": "integer"}, {"type": "null"}]
            },
            "score": {"maximum": float(limit), "type": "number"},
            "type": {"maximum": limit, "minimum": 1.0, "type": "integer"},
        }
    )


def test_compile_refuses_nul_string_in_ast_pydantic_field(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    path.write_bytes(
        b"from pydantic import BaseModel, Field\n"
        b"from kora.graph import PARAMS, Harness, Input, Runtime, "
        b"StructuredOutput, graph, node\n\n"
        b"class Bad(BaseModel):\n"
        b'    value: str = Field(description="a\x00b")\n'
        b'@graph(namespace="default", runtime=Runtime.LOCAL)\n'
        b"def bad() -> None:\n"
        b'    _a = node.agent("a", harness=Harness.CODEX, prompt="p",'
        b' inputs=[Input("data", PARAMS)],'
        b' outputs=[StructuredOutput("summary")], output_schema=Bad)\n'
    )

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert [error.code for error in result.diagnostics.errors] == ["DSL016"]
