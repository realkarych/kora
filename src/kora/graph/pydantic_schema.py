import ast
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from types import UnionType
from typing import Annotated, Literal, Union, cast, get_args, get_origin

from pydantic import (
    BaseModel,
    PydanticInvalidForJsonSchema,
    PydanticSchemaGenerationError,
    TypeAdapter,
    ValidationError,
)
from pydantic_core import PydanticUndefined

from kora.graph.source import SourceRefusal
from kora.ir.contracts import SCHEMA_DIALECT
from kora.ir.json import JsonObject, JsonShapeError, JsonValue, parse_json_object
from kora.ir.text import PLACEHOLDERS, utf8_length

MAX_SCHEMA_DEPTH = 16
MAX_EXPANDED_NODES = 2048
MAX_FIELD_LENGTH = 2**64 - 1
INTEGER_CONSTRAINT: TypeAdapter[int] = TypeAdapter(int)
FLOAT_CONSTRAINT: TypeAdapter[float] = TypeAdapter(float)
PROTECTED_METHODS = frozenset(
    name
    for name in vars(BaseModel)
    if name.startswith(("model_validate", "model_dump"))
)
SUPPORTED_PYDANTIC_IMPORTS: frozenset[str] = frozenset(
    {"BaseModel", "ConfigDict", "Field"}
)
SUPPORTED_TYPING_IMPORTS: frozenset[str] = frozenset({"Literal", "Optional"})
ALLOWED_MODEL_CONFIG_KEYS: frozenset[str] = frozenset({"extra"})
PRIMITIVE_TYPES: dict[type, str] = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
}
AST_PRIMITIVE_TYPES: dict[str, str] = {
    "str": "string",
    "int": "integer",
    "float": "number",
    "bool": "boolean",
}
ALLOWED_SCHEMA_KEYWORDS: frozenset[str] = frozenset(
    {
        "$schema",
        "additionalProperties",
        "anyOf",
        "const",
        "default",
        "description",
        "enum",
        "exclusiveMaximum",
        "exclusiveMinimum",
        "items",
        "maxItems",
        "maxLength",
        "maximum",
        "minItems",
        "minLength",
        "minimum",
        "multipleOf",
        "properties",
        "required",
        "title",
        "type",
    }
)
ALLOWED_FIELD_KEYWORDS: frozenset[str] = frozenset(
    {
        "default",
        "description",
        "ge",
        "gt",
        "le",
        "lt",
        "max_length",
        "min_length",
        "multiple_of",
        "title",
    }
)
ALLOWED_EXTRA_MODES: frozenset[str] = frozenset({"forbid", "ignore"})
NUMERIC_BOUND_KEYWORDS: dict[str, str] = {
    "gt": "exclusiveMinimum",
    "ge": "minimum",
    "lt": "exclusiveMaximum",
    "le": "maximum",
    "multiple_of": "multipleOf",
}
LENGTH_KEYWORDS: dict[str, tuple[str, str]] = {
    "min_length": ("minLength", "minItems"),
    "max_length": ("maxLength", "maxItems"),
}
DEFS_PREFIX = "#/$defs/"


class PydanticSchemaError(SourceRefusal):
    """Raised when a Pydantic model cannot be lowered to Kora's JSON Schema subset."""

    def __init__(self, message: str, line: int | None = None) -> None:
        super().__init__(message, line, "DSL016")


@dataclass(frozen=True, slots=True)
class PrimitiveType:
    json_type: str


@dataclass(frozen=True, slots=True)
class ListType:
    item: "FieldType"


@dataclass(frozen=True, slots=True)
class LiteralType:
    values: tuple[JsonValue, ...]


@dataclass(frozen=True, slots=True)
class OptionalType:
    inner: "FieldType"


@dataclass(frozen=True, slots=True)
class ModelRefType:
    name: str


FieldType = PrimitiveType | ListType | LiteralType | OptionalType | ModelRefType


@dataclass(frozen=True, slots=True)
class FieldSpec:
    name: str
    annotation: FieldType
    has_default: bool
    default: JsonValue
    description: str | None
    title: str | None
    constraints: dict[str, int | float]
    line: int


@dataclass(frozen=True, slots=True)
class ModelSpec:
    name: str
    fields: tuple[FieldSpec, ...]
    line: int


def _is_finite_json_scalar(value: object) -> bool:
    if value is None or type(value) is bool or type(value) is int or type(value) is str:
        return True
    if type(value) is float:
        return math.isfinite(value)
    return False


def _validate_ir_string(text: str, line: int | None) -> str:
    if "\x00" in text or utf8_length(text) is None:
        raise PydanticSchemaError("A schema string contains invalid IR text.", line)
    if line is not None and any(marker in text for marker in PLACEHOLDERS):
        raise PydanticSchemaError(
            "Templates and command placeholders are unavailable in this mode.", line
        )
    return text


def _json_scalar_type(value: JsonValue) -> str:
    if value is None:
        return "null"
    if type(value) is bool:
        return "boolean"
    if type(value) is int:
        return "integer"
    if type(value) is float:
        return "number"
    if type(value) is str:
        return "string"
    raise PydanticSchemaError("Literal values must be JSON scalars.")


def _integer_constraint(value: float) -> int | float:
    if value.is_integer() and Decimal(repr(value)) != int(value):
        return int(value)
    return value


def _canonicalize_value(value: JsonValue, *, key: str | None = None) -> JsonValue:
    if isinstance(value, dict):
        return {
            name: _canonicalize_value(value[name], key=name) for name in sorted(value)
        }
    if isinstance(value, list):
        items = [_canonicalize_value(item) for item in value]
        if key == "required" and all(type(item) is str for item in items):
            return cast("list[JsonValue]", sorted(cast("list[str]", items)))
        return items
    if type(value) is float and not math.isfinite(value):
        raise PydanticSchemaError("Schema numbers must be finite.")
    return value


class _ExpansionBudget:
    def __init__(self, limit: int = MAX_EXPANDED_NODES) -> None:
        self.remaining = limit

    def spend(self, line: int | None = None, count: int = 1) -> None:
        if count > self.remaining:
            raise PydanticSchemaError(
                "Schema exceeds the maximum expanded node limit.", line
            )
        self.remaining -= count


def _json_shape_error(error: JsonShapeError, line: int | None) -> PydanticSchemaError:
    if error.rule == "json_depth":
        return PydanticSchemaError("Schema exceeds the maximum nesting depth.", line)
    if error.rule == "json_size":
        return PydanticSchemaError("Schema exceeds the maximum size.", line)
    return PydanticSchemaError("Schema contains an invalid JSON value.", line)


def canonicalize_schema(schema: JsonObject, *, line: int | None = None) -> JsonObject:
    try:
        return parse_json_object(_canonicalize_value(schema))
    except JsonShapeError as error:
        raise _json_shape_error(error, line) from None


def _deduplicate_literal(values: Sequence[JsonValue]) -> list[JsonValue]:
    result: list[JsonValue] = []
    for item in values:
        if any(
            type(existing) is type(item) and existing == item for existing in result
        ):
            continue
        result.append(item)
    return result


def _literal_schema(values: Sequence[JsonValue]) -> JsonObject:
    unique = _deduplicate_literal(values)
    types = {_json_scalar_type(item) for item in unique}
    result: JsonObject = {}
    if len(unique) == 1:
        result["const"] = unique[0]
    else:
        result["enum"] = unique
    if len(types) == 1:
        result["type"] = next(iter(types))
    return result


def _is_model_subclass(candidate: object) -> bool:
    return (
        isinstance(candidate, type)
        and issubclass(candidate, BaseModel)
        and candidate is not BaseModel
    )


def _check_runtime_extra(model: type[BaseModel]) -> None:
    for key in model.model_config:
        if key not in ALLOWED_MODEL_CONFIG_KEYS:
            raise PydanticSchemaError(f"Unsupported Pydantic model_config key '{key}'.")
    extra = model.model_config.get("extra")
    if extra == "allow":
        raise PydanticSchemaError("Pydantic models must not allow extra properties.")
    if extra is not None and extra not in ALLOWED_EXTRA_MODES:
        raise PydanticSchemaError("Unsupported Pydantic extra property mode.")


def _unwrap_annotated(annotation: object) -> object:
    current = annotation
    while get_origin(current) is Annotated:
        args = get_args(current)
        if not args:
            raise PydanticSchemaError("Unsupported Annotated field type.")
        current = args[0]
    return current


def _validate_runtime_annotation(
    annotation: object,
    active: frozenset[type[BaseModel]],
    depth: int,
    memo: dict[type[BaseModel], int],
) -> int:
    if depth > MAX_SCHEMA_DEPTH:
        raise PydanticSchemaError("Schema exceeds the maximum nesting depth.")
    current = _unwrap_annotated(annotation)
    if isinstance(current, type) and current in PRIMITIVE_TYPES:
        return 0
    if _is_model_subclass(current):
        nested = cast("type[BaseModel]", current)
        if nested in active:
            raise PydanticSchemaError("Recursive Pydantic models are not supported.")
        return _validate_runtime_model(nested, active | {nested}, depth, memo)
    origin = get_origin(current)
    args = get_args(current)
    if origin is list:
        if len(args) != 1:
            raise PydanticSchemaError("Use list[T] with an explicit element type.")
        return 1 + _validate_runtime_annotation(args[0], active, depth + 1, memo)
    if origin is Literal:
        if not args:
            raise PydanticSchemaError("Literal must declare at least one value.")
        for item in args:
            if not _is_finite_json_scalar(item):
                raise PydanticSchemaError("Literal values must be finite JSON scalars.")
            if type(item) is str:
                _validate_ir_string(item, None)
        unique_count = len(_deduplicate_literal(list(args)))
        if unique_count > 1:
            if depth + 1 > MAX_SCHEMA_DEPTH:
                raise PydanticSchemaError("Schema exceeds the maximum nesting depth.")
            return 1
        return 0
    if origin is Union or origin is UnionType:
        non_none = [item for item in args if item is not type(None)]
        if len(non_none) != 1 or len(args) == len(non_none):
            raise PydanticSchemaError(
                "Only Optional[T] / T | None unions are supported."
            )
        return 2 + _validate_runtime_annotation(non_none[0], active, depth + 2, memo)
    raise PydanticSchemaError("Unsupported field type in Pydantic model.")


def _validate_runtime_model(
    model: type[BaseModel],
    active: frozenset[type[BaseModel]],
    depth: int,
    memo: dict[type[BaseModel], int],
) -> int:
    cached = memo.get(model)
    if cached is not None:
        if depth + cached > MAX_SCHEMA_DEPTH:
            raise PydanticSchemaError("Schema exceeds the maximum nesting depth.")
        return cached
    if depth > MAX_SCHEMA_DEPTH:
        raise PydanticSchemaError("Schema exceeds the maximum nesting depth.")
    _check_runtime_extra(model)
    max_subtree = 2 if model.model_fields else 1
    for field_name, field_info in model.model_fields.items():
        if (
            field_info.alias is not None
            or field_info.validation_alias is not None
            or field_info.serialization_alias is not None
        ):
            raise PydanticSchemaError(f"Field '{field_name}' may not declare aliases.")
        if field_info.default_factory is not None:
            raise PydanticSchemaError(
                f"Field '{field_name}' may not declare a default_factory."
            )
        if field_info.json_schema_extra is not None:
            raise PydanticSchemaError(
                f"Field '{field_name}' may not declare json_schema_extra."
            )
        if field_info.examples is not None:
            raise PydanticSchemaError(f"Field '{field_name}' may not declare examples.")
        if field_info.exclude is True:
            raise PydanticSchemaError(f"Field '{field_name}' may not be excluded.")
        if field_info.default is not PydanticUndefined:
            if not _is_finite_json_scalar(field_info.default):
                raise PydanticSchemaError(
                    f"Field '{field_name}' default must be a finite JSON scalar."
                )
            if type(field_info.default) is str:
                _validate_ir_string(field_info.default, None)
        if field_info.description is not None:
            _validate_ir_string(field_info.description, None)
        if field_info.title is not None:
            _validate_ir_string(field_info.title, None)
        field_depth = _validate_runtime_annotation(
            field_info.annotation, active, depth + 2, memo
        )
        max_subtree = max(max_subtree, 2 + field_depth)
    if depth + max_subtree > MAX_SCHEMA_DEPTH:
        raise PydanticSchemaError("Schema exceeds the maximum nesting depth.")
    memo[model] = max_subtree
    return max_subtree


def _explicit_titles(model: type[BaseModel]) -> dict[str, str]:
    titles: dict[str, str] = {}
    for name, info in model.model_fields.items():
        if info.title is not None:
            titles[name] = info.title
    return titles


def _collect_explicit_titles(root: type[BaseModel]) -> dict[str, dict[str, str]]:
    collected: dict[type[BaseModel], dict[str, str]] = {}
    seen_names: dict[str, type[BaseModel]] = {}
    pending: list[type[BaseModel]] = [root]
    while pending:
        model = pending.pop()
        if model in collected:
            continue
        existing = seen_names.get(model.__name__)
        if existing is not None and existing is not model:
            raise PydanticSchemaError(
                "Nested Pydantic models must have distinct class names."
            )
        seen_names[model.__name__] = model
        collected[model] = _explicit_titles(model)
        for info in model.model_fields.values():
            stack: list[object] = [info.annotation]
            while stack:
                item = _unwrap_annotated(stack.pop())
                if _is_model_subclass(item):
                    pending.append(cast("type[BaseModel]", item))
                elif get_origin(item) in (list, Union, UnionType):
                    stack.extend(get_args(item))
    return {model.__name__: titles for model, titles in collected.items()}


def _inline_runtime_node(
    node: JsonValue,
    defs: Mapping[str, JsonObject],
    active: frozenset[str],
    depth: int,
    budget: _ExpansionBudget,
    *,
    is_root: bool,
    keep_title: bool,
    model_titles: Mapping[str, Mapping[str, str]],
    def_name: str | None = None,
) -> JsonValue:
    if depth > MAX_SCHEMA_DEPTH:
        raise PydanticSchemaError("Schema exceeds the maximum nesting depth.")
    budget.spend(None)
    if not isinstance(node, dict):
        if type(node) is float and not math.isfinite(node):
            raise PydanticSchemaError("Schema numbers must be finite.")
        return node
    working = dict(node)
    if "$ref" in working:
        reference = working.pop("$ref")
        if type(reference) is not str or not reference.startswith(DEFS_PREFIX):
            raise PydanticSchemaError("Only local model $ref targets are supported.")
        target_name = reference.removeprefix(DEFS_PREFIX)
        if target_name in active:
            raise PydanticSchemaError("Recursive Pydantic models are not supported.")
        target = defs.get(target_name)
        if target is None:
            raise PydanticSchemaError("Unresolved model reference in Pydantic schema.")
        inlined = _inline_runtime_node(
            target,
            defs,
            active | {target_name},
            depth,
            budget,
            is_root=False,
            keep_title=False,
            model_titles=model_titles,
            def_name=target_name,
        )
        if not isinstance(inlined, dict):
            raise PydanticSchemaError("Model reference must resolve to an object.")
        merged = dict(inlined)
        for key, value in working.items():
            if key not in ALLOWED_SCHEMA_KEYWORDS:
                raise PydanticSchemaError(f"Unsupported schema keyword '{key}'.")
            if key == "title" and not keep_title:
                continue
            merged[key] = _inline_runtime_node(
                value,
                defs,
                active,
                depth + 1,
                budget,
                is_root=False,
                keep_title=True,
                model_titles=model_titles,
            )
        return merged

    result: JsonObject = {}
    is_object = working.get("type") == "object"
    for key, value in working.items():
        if key == "$defs":
            continue
        if key not in ALLOWED_SCHEMA_KEYWORDS:
            raise PydanticSchemaError(f"Unsupported schema keyword '{key}'.")
        if key == "title" and not keep_title:
            continue
        if key == "properties":
            if not isinstance(value, dict):
                raise PydanticSchemaError("Model properties must be an object.")
            if depth + 1 > MAX_SCHEMA_DEPTH:
                raise PydanticSchemaError("Schema exceeds the maximum nesting depth.")
            budget.spend(None)
            empty_titles: Mapping[str, str] = {}
            titles = (
                model_titles.get(def_name, empty_titles) if def_name else empty_titles
            )
            props: JsonObject = {}
            for prop_name, prop_schema in value.items():
                props[prop_name] = _inline_runtime_node(
                    prop_schema,
                    defs,
                    active,
                    depth + 2,
                    budget,
                    is_root=False,
                    keep_title=prop_name in titles,
                    model_titles=model_titles,
                )
            result["properties"] = props
        elif key == "items":
            result["items"] = _inline_runtime_node(
                value,
                defs,
                active,
                depth + 1,
                budget,
                is_root=False,
                keep_title=False,
                model_titles=model_titles,
            )
        elif key == "anyOf":
            if not isinstance(value, list):
                raise PydanticSchemaError("anyOf must be a list of schemas.")
            if depth + 1 > MAX_SCHEMA_DEPTH:
                raise PydanticSchemaError("Schema exceeds the maximum nesting depth.")
            budget.spend(None)
            result["anyOf"] = [
                _inline_runtime_node(
                    branch,
                    defs,
                    active,
                    depth + 2,
                    budget,
                    is_root=False,
                    keep_title=False,
                    model_titles=model_titles,
                )
                for branch in value
            ]
        elif key == "additionalProperties":
            if value is not False:
                raise PydanticSchemaError(
                    "Pydantic models must not allow additional properties."
                )
            result["additionalProperties"] = False
        elif key in ("enum", "required"):
            if not isinstance(value, list):
                raise PydanticSchemaError(f"Schema keyword '{key}' must be a list.")
            if depth + 1 > MAX_SCHEMA_DEPTH:
                raise PydanticSchemaError("Schema exceeds the maximum nesting depth.")
            budget.spend(None)
            result[key] = [
                _inline_runtime_node(
                    item,
                    defs,
                    active,
                    depth + 2,
                    budget,
                    is_root=False,
                    keep_title=False,
                    model_titles=model_titles,
                )
                for item in value
            ]
        else:
            if type(value) is float:
                if not math.isfinite(value):
                    raise PydanticSchemaError("Schema numbers must be finite.")
                if (
                    working.get("type") == "integer"
                    and key in NUMERIC_BOUND_KEYWORDS.values()
                ):
                    value = _integer_constraint(value)
            if type(value) is str:
                _validate_ir_string(value, None)
            budget.spend(None)
            result[key] = value
    if is_object:
        if "properties" not in result:
            raise PydanticSchemaError("Untyped dict objects are not supported.")
        result["additionalProperties"] = False
    if is_root and not is_object:
        raise PydanticSchemaError("Root Pydantic schema must be an object.")
    return result


def lower_pydantic_schema(
    model: type[BaseModel], *, include_dialect: bool = False
) -> JsonObject:
    """Convert a BaseModel class into the JSON schema Kora uses for a graph.

    Pass the class itself. Set include_dialect=True to include the Draft 2020-12
    schema URI. Unsupported fields, recursive models and model instances raise
    PydanticSchemaError. In graph.py pass the class directly to params or
    output_schema instead of calling this helper.
    """
    if isinstance(model, BaseModel):
        raise PydanticSchemaError("Pass a BaseModel subclass, not an instance.")
    if not _is_model_subclass(model):
        raise PydanticSchemaError("Expected a Pydantic BaseModel subclass.")
    _validate_runtime_model(model, frozenset({model}), 1, {})
    model_titles = _collect_explicit_titles(model)
    try:
        raw_schema = parse_json_object(model.model_json_schema())
    except (
        PydanticInvalidForJsonSchema,
        PydanticSchemaGenerationError,
        JsonShapeError,
        RecursionError,
        ValueError,
        TypeError,
    ):
        raise PydanticSchemaError(
            "Could not generate a supported JSON Schema from this model."
        ) from None
    raw_defs = raw_schema.get("$defs")
    defs: dict[str, JsonObject] = {}
    if raw_defs is not None:
        if not isinstance(raw_defs, dict):
            raise PydanticSchemaError("Schema $defs must be an object.")
        for def_name, def_value in raw_defs.items():
            if not isinstance(def_value, dict):
                raise PydanticSchemaError("Schema definition must be an object.")
            defs[def_name] = def_value
    lowered = _inline_runtime_node(
        raw_schema,
        defs,
        frozenset({model.__name__}),
        1,
        _ExpansionBudget(),
        is_root=True,
        keep_title=False,
        model_titles=model_titles,
        def_name=model.__name__,
    )
    if not isinstance(lowered, dict):
        raise PydanticSchemaError("Root Pydantic schema must be an object.")
    if include_dialect:
        lowered["$schema"] = SCHEMA_DIALECT
    return canonicalize_schema(lowered)


def _ast_string(expr: ast.expr, line: int) -> str:
    if not isinstance(expr, ast.Constant) or not isinstance(expr.value, str):
        raise PydanticSchemaError("Use a literal Python string for this value.", line)
    return _validate_ir_string(expr.value, expr.lineno)


def _ast_json_scalar(expr: ast.expr) -> JsonValue:
    if isinstance(expr, ast.Constant):
        value: object = expr.value
        if value is None or type(value) is bool or type(value) is int:
            return value
        if type(value) is float:
            if not math.isfinite(value):
                raise PydanticSchemaError("Schema numbers must be finite.", expr.lineno)
            return value
        if type(value) is str:
            return _validate_ir_string(value, expr.lineno)
    if (
        isinstance(expr, ast.UnaryOp)
        and isinstance(expr.op, ast.USub)
        and isinstance(expr.operand, ast.Constant)
    ):
        number: object = expr.operand.value
        if type(number) is int:
            return -number
        if type(number) is float:
            if not math.isfinite(number):
                raise PydanticSchemaError("Schema numbers must be finite.", expr.lineno)
            return -number
    raise PydanticSchemaError("Use a finite JSON scalar literal.", expr.lineno)


def _ast_number(expr: ast.expr, *, integer: bool) -> int | float:
    scalar = _ast_json_scalar(expr)
    if type(scalar) is not int and type(scalar) is not float:
        raise PydanticSchemaError("Use a finite numeric literal.", expr.lineno)
    adapter = INTEGER_CONSTRAINT if integer else FLOAT_CONSTRAINT
    try:
        adapter.validate_python(scalar)
    except ValidationError:
        raise PydanticSchemaError(
            "Use a whole number that Pydantic accepts as an int constraint."
            if integer
            else "Use a constraint within the float range.",
            expr.lineno,
        ) from None
    if integer and type(scalar) is float:
        return _integer_constraint(scalar)
    return scalar


def _ast_length(expr: ast.expr) -> int:
    scalar = _ast_json_scalar(expr)
    if type(scalar) is not int or not 0 <= scalar <= MAX_FIELD_LENGTH:
        raise PydanticSchemaError(
            "Use an unsigned 64-bit integer for a length.", expr.lineno
        )
    return scalar


def _parse_ast_annotation(
    expr: ast.expr,
    declared_models: frozenset[str],
    typing_names: frozenset[str],
) -> FieldType:
    if isinstance(expr, ast.Name):
        if expr.id in AST_PRIMITIVE_TYPES:
            return PrimitiveType(AST_PRIMITIVE_TYPES[expr.id])
        if expr.id in declared_models:
            return ModelRefType(expr.id)
        raise PydanticSchemaError(
            "Unsupported field type in Pydantic model.", expr.lineno
        )
    if isinstance(expr, ast.Constant) and type(expr.value) is str:
        if expr.value in declared_models:
            return ModelRefType(expr.value)
        raise PydanticSchemaError(
            "Unsupported forward reference in Pydantic model.", expr.lineno
        )
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.BitOr):
        left_none = isinstance(expr.left, ast.Constant) and expr.left.value is None
        right_none = isinstance(expr.right, ast.Constant) and expr.right.value is None
        if left_none == right_none:
            raise PydanticSchemaError(
                "Only Optional[T] / T | None unions are supported.", expr.lineno
            )
        inner_expr = expr.right if left_none else expr.left
        inner = _parse_ast_annotation(inner_expr, declared_models, typing_names)
        if isinstance(inner, OptionalType):
            return inner
        return OptionalType(inner)
    if isinstance(expr, ast.Subscript) and isinstance(expr.value, ast.Name):
        name = expr.value.id
        if name == "list":
            if isinstance(expr.slice, ast.Tuple):
                raise PydanticSchemaError(
                    "Use list[T] with a single element type.", expr.lineno
                )
            item = _parse_ast_annotation(expr.slice, declared_models, typing_names)
            return ListType(item)
        if name == "Optional":
            if "Optional" not in typing_names:
                raise PydanticSchemaError(
                    "Import Optional from typing before using it.", expr.lineno
                )
            if isinstance(expr.slice, ast.Tuple):
                raise PydanticSchemaError(
                    "Use Optional[T] with a single type.", expr.lineno
                )
            inner = _parse_ast_annotation(expr.slice, declared_models, typing_names)
            if isinstance(inner, OptionalType):
                return inner
            return OptionalType(inner)
        if name == "Literal":
            if "Literal" not in typing_names:
                raise PydanticSchemaError(
                    "Import Literal from typing before using it.", expr.lineno
                )
            elts = (
                expr.slice.elts if isinstance(expr.slice, ast.Tuple) else [expr.slice]
            )
            if not elts:
                raise PydanticSchemaError(
                    "Literal must declare at least one value.", expr.lineno
                )
            return LiteralType(tuple(_ast_json_scalar(item) for item in elts))
    raise PydanticSchemaError("Unsupported field type in Pydantic model.", expr.lineno)


def _parse_constraint(
    annotation: FieldType, keyword: str, value: ast.expr, line: int
) -> tuple[str, int | float]:
    target = annotation.inner if isinstance(annotation, OptionalType) else annotation
    if keyword in LENGTH_KEYWORDS:
        str_key, list_key = LENGTH_KEYWORDS[keyword]
        if isinstance(target, PrimitiveType) and target.json_type == "string":
            return str_key, _ast_length(value)
        if isinstance(target, ListType):
            return list_key, _ast_length(value)
        raise PydanticSchemaError(
            f"Field constraint '{keyword}' requires a str or list field.", line
        )
    if keyword in NUMERIC_BOUND_KEYWORDS:
        if isinstance(target, PrimitiveType) and target.json_type in (
            "integer",
            "number",
        ):
            number = _ast_number(value, integer=target.json_type == "integer")
            if keyword == "multiple_of" and number <= 0:
                raise PydanticSchemaError("Field multiple_of must be positive.", line)
            return NUMERIC_BOUND_KEYWORDS[keyword], number
        raise PydanticSchemaError(
            f"Field constraint '{keyword}' requires an int or float field.", line
        )
    raise PydanticSchemaError(f"Unsupported Field keyword '{keyword}'.", line)


def _parse_field_value(
    value: ast.expr | None,
    annotation: FieldType,
    pydantic_names: frozenset[str],
) -> tuple[bool, JsonValue, str | None, str | None, dict[str, int | float]]:
    if value is None:
        return False, None, None, None, {}
    if (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Name)
        and value.func.id == "Field"
    ):
        if "Field" not in pydantic_names:
            raise PydanticSchemaError(
                "Import Field from pydantic before using it.", value.lineno
            )
        has_default = False
        default: JsonValue = None
        if len(value.args) > 1:
            raise PydanticSchemaError(
                "Field accepts at most one positional default.", value.lineno
            )
        if len(value.args) == 1:
            arg = value.args[0]
            if not (isinstance(arg, ast.Constant) and arg.value is Ellipsis):
                has_default = True
                default = _ast_json_scalar(arg)
        seen: set[str] = set()
        description: str | None = None
        title: str | None = None
        constraints: dict[str, int | float] = {}
        for keyword in value.keywords:
            key = keyword.arg
            if key is None or key in seen:
                raise PydanticSchemaError(
                    "Use each Field keyword once.", keyword.lineno
                )
            seen.add(key)
            if key not in ALLOWED_FIELD_KEYWORDS:
                raise PydanticSchemaError(
                    f"Unsupported Field keyword '{key}'.", keyword.lineno
                )
            if key == "default":
                if value.args:
                    raise PydanticSchemaError(
                        "Specify Field default once.", keyword.lineno
                    )
                if not (
                    isinstance(keyword.value, ast.Constant)
                    and keyword.value.value is Ellipsis
                ):
                    has_default = True
                    default = _ast_json_scalar(keyword.value)
            elif key == "description":
                description = _ast_string(keyword.value, keyword.lineno)
            elif key == "title":
                title = _ast_string(keyword.value, keyword.lineno)
            else:
                schema_key, number = _parse_constraint(
                    annotation, key, keyword.value, keyword.lineno
                )
                constraints[schema_key] = number
        return has_default, default, description, title, constraints
    return True, _ast_json_scalar(value), None, None, {}


def _check_model_config(statement: ast.Assign, pydantic_names: frozenset[str]) -> None:
    if "ConfigDict" not in pydantic_names:
        raise PydanticSchemaError(
            "Import ConfigDict from pydantic before using it.", statement.lineno
        )
    value = statement.value
    if (
        not isinstance(value, ast.Call)
        or not isinstance(value.func, ast.Name)
        or value.func.id != "ConfigDict"
        or value.args
    ):
        raise PydanticSchemaError(
            "Declare model_config with ConfigDict keyword arguments.", statement.lineno
        )
    seen: set[str] = set()
    for keyword in value.keywords:
        if keyword.arg != "extra" or keyword.arg in seen:
            raise PydanticSchemaError(
                "Only ConfigDict(extra=...) is supported.", keyword.lineno
            )
        seen.add(keyword.arg)
        mode = _ast_string(keyword.value, keyword.lineno)
        if mode not in ALLOWED_EXTRA_MODES:
            raise PydanticSchemaError(
                "Pydantic models must not allow extra properties.", keyword.lineno
            )


def parse_model_classes(
    statements: Sequence[ast.stmt],
    *,
    reserved_names: frozenset[str],
    pydantic_names: frozenset[str],
    typing_names: frozenset[str],
) -> dict[str, ModelSpec]:
    if not statements:
        return {}
    if "BaseModel" not in pydantic_names:
        raise PydanticSchemaError(
            "Import BaseModel from pydantic before declaring models.",
            statements[0].lineno,
        )
    class_defs: list[ast.ClassDef] = []
    declared: set[str] = set()
    for statement in statements:
        if not isinstance(statement, ast.ClassDef):
            raise PydanticSchemaError(
                "Only BaseModel classes may precede the graph function.",
                statement.lineno,
            )
        if (
            statement.decorator_list
            or statement.keywords
            or len(statement.bases) != 1
            or not isinstance(statement.bases[0], ast.Name)
            or statement.bases[0].id != "BaseModel"
        ):
            raise PydanticSchemaError(
                "Declare plain classes inheriting directly from BaseModel.",
                statement.lineno,
            )
        if statement.name in reserved_names or statement.name in declared:
            raise PydanticSchemaError(
                "Use a distinct non-reserved name for each model class.",
                statement.lineno,
            )
        declared.add(statement.name)
        class_defs.append(statement)
    declared_frozen = frozenset(declared)
    models: dict[str, ModelSpec] = {}
    for class_def in class_defs:
        fields: list[FieldSpec] = []
        seen_fields: set[str] = set()
        saw_config = False
        for item in class_def.body:
            if isinstance(item, ast.Pass):
                continue
            if (
                isinstance(item, ast.Assign)
                and len(item.targets) == 1
                and isinstance(item.targets[0], ast.Name)
                and item.targets[0].id == "model_config"
            ):
                if saw_config:
                    raise PydanticSchemaError(
                        "Declare model_config at most once.", item.lineno
                    )
                _check_model_config(item, pydantic_names)
                saw_config = True
                continue
            if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                name = item.target.id
                if name in PROTECTED_METHODS:
                    raise PydanticSchemaError(
                        "Do not override a protected BaseModel method.",
                        item.lineno,
                    )
                if (
                    name == "model_config"
                    or name in seen_fields
                    or name.startswith("_")
                ):
                    raise PydanticSchemaError(
                        "Declare each model field with a unique public name.",
                        item.lineno,
                    )
                seen_fields.add(name)
                annotation = _parse_ast_annotation(
                    item.annotation, declared_frozen, typing_names
                )
                has_default, default, description, title, constraints = (
                    _parse_field_value(item.value, annotation, pydantic_names)
                )
                fields.append(
                    FieldSpec(
                        name,
                        annotation,
                        has_default,
                        default,
                        description,
                        title,
                        constraints,
                        item.lineno,
                    )
                )
                continue
            raise PydanticSchemaError(
                "Model body may contain only typed fields, model_config, or pass.",
                item.lineno,
            )
        models[class_def.name] = ModelSpec(
            class_def.name, tuple(fields), class_def.lineno
        )
    return models


def _lower_ast_type(
    field_type: FieldType,
    models: Mapping[str, ModelSpec],
    active: frozenset[str],
    depth: int,
    budget: _ExpansionBudget,
    line: int,
) -> JsonObject:
    if depth > MAX_SCHEMA_DEPTH:
        raise PydanticSchemaError("Schema exceeds the maximum nesting depth.", line)
    budget.spend(line)
    if isinstance(field_type, PrimitiveType):
        return {"type": field_type.json_type}
    if isinstance(field_type, ListType):
        return {
            "type": "array",
            "items": _lower_ast_type(
                field_type.item, models, active, depth + 1, budget, line
            ),
        }
    if isinstance(field_type, LiteralType):
        unique_count = len(_deduplicate_literal(field_type.values))
        if unique_count > 1 and depth + 1 > MAX_SCHEMA_DEPTH:
            raise PydanticSchemaError("Schema exceeds the maximum nesting depth.", line)
        budget.spend(line, unique_count)
        return _literal_schema(field_type.values)
    if isinstance(field_type, OptionalType):
        if depth + 1 > MAX_SCHEMA_DEPTH:
            raise PydanticSchemaError("Schema exceeds the maximum nesting depth.", line)
        budget.spend(line)
        return {
            "anyOf": [
                _lower_ast_type(
                    field_type.inner, models, active, depth + 2, budget, line
                ),
                {"type": "null"},
            ]
        }
    target = models.get(field_type.name)
    if target is None:
        raise PydanticSchemaError("Unknown model reference.", line)
    if field_type.name in active:
        raise PydanticSchemaError("Recursive Pydantic models are not supported.", line)
    return _lower_ast_model_spec(
        target, models, active | {field_type.name}, depth, budget
    )


def _lower_ast_model_spec(
    model: ModelSpec,
    models: Mapping[str, ModelSpec],
    active: frozenset[str],
    depth: int,
    budget: _ExpansionBudget,
) -> JsonObject:
    if depth > MAX_SCHEMA_DEPTH:
        raise PydanticSchemaError(
            "Schema exceeds the maximum nesting depth.", model.line
        )
    budget.spend(model.line)
    if model.fields and depth + 1 > MAX_SCHEMA_DEPTH:
        raise PydanticSchemaError(
            "Schema exceeds the maximum nesting depth.", model.line
        )
    budget.spend(model.line)
    properties: JsonObject = {}
    required: list[str] = []
    for field in model.fields:
        schema = _lower_ast_type(
            field.annotation, models, active, depth + 2, budget, field.line
        )
        if field.constraints:
            if isinstance(field.annotation, OptionalType):
                branches = cast("list[JsonObject]", schema["anyOf"])
                branches[0].update(field.constraints)
            else:
                schema.update(field.constraints)
        if field.description is not None:
            schema["description"] = field.description
        if field.title is not None:
            schema["title"] = field.title
        if field.has_default:
            schema["default"] = field.default
        else:
            required.append(field.name)
        properties[field.name] = schema
    result: JsonObject = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        result["required"] = cast("list[JsonValue]", required)
    return result


def lower_ast_model(
    name: str,
    models: Mapping[str, ModelSpec],
    *,
    line: int,
    include_dialect: bool = False,
) -> JsonObject:
    spec = models.get(name)
    if spec is None:
        raise PydanticSchemaError("Unknown BaseModel reference.", line)
    lowered = _lower_ast_model_spec(
        spec, models, frozenset({name}), 1, _ExpansionBudget()
    )
    if include_dialect:
        lowered["$schema"] = SCHEMA_DIALECT
    return canonicalize_schema(lowered, line=line)
