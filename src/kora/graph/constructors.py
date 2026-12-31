import ast
import math
from dataclasses import MISSING, fields
from enum import Enum

from kora.graph.authoring import (
    ApprovalBindings,
    Case,
    Coalesce,
    CompareSets,
    Constant,
    Copy,
    Dependency,
    Export,
    Input,
    Merge,
    PickWinner,
    Project,
    Property,
    Review,
    Rotation,
    RotationTarget,
    Schema,
    StructuredOutput,
    VcsRef,
)
from kora.graph.choices import JsonType, MergeMode
from kora.graph.source import SourceRefusal, literal
from kora.ir.json import JsonObject, JsonShapeError, JsonValue, parse_json_object
from kora.ir.schema_locations import LISTED_SCHEMAS, NAMED_SCHEMAS, SINGLE_SCHEMAS
from kora.policy import Retry
from kora.policy.declarations import Config

_OPERATIONS = (Project, Merge, CompareSets, PickWinner)
_PROJECTIONS = (Copy, Constant, Coalesce)
CONFIG_NAMES = frozenset(
    cls.__name__
    for cls in (
        Input,
        StructuredOutput,
        VcsRef,
        Export,
        ApprovalBindings,
        Case,
        Retry,
        Review,
        Rotation,
        RotationTarget,
        Schema,
        Property,
        Dependency,
        *_OPERATIONS,
        *_PROJECTIONS,
    )
)


def choice(
    value: ast.expr,
    enum: type[Enum],
    code: str = "DSL016",
    *,
    allowed: tuple[Enum, ...] | None = None,
) -> str:
    members = tuple(enum) if allowed is None else allowed
    if (
        isinstance(value, ast.Attribute)
        and isinstance(value.value, ast.Name)
        and value.value.id == enum.__name__
    ):
        for member in members:
            if value.attr == member.name and isinstance(member.value, str):
                return member.value
    raise SourceRefusal(
        f"Use a {enum.__name__} member.",
        value.lineno,
        code,
        hint="Choose "
        + ", ".join(f"{enum.__name__}.{item.name}" for item in members)
        + ".",
    )


def _field_hint(cls: type[Config]) -> str:
    if cls is Retry:
        return (
            "For example, Retry(max_attempts=2, retry_on=[RetryOn.ARTIFACT_INVALID])."
        )
    if cls is Schema:
        return "Use Schema fields such as type, properties, required and items."
    return "Supported fields: " + ", ".join(field.name for field in fields(cls)) + "."


def config_fields(
    value: ast.expr, cls: type[Config], code: str = "DSL003"
) -> dict[str, ast.expr]:
    name = cls.__name__
    if (
        not isinstance(value, ast.Call)
        or not isinstance(value.func, ast.Name)
        or value.func.id != name
    ):
        raise SourceRefusal(
            f"Use {name}(...) here.", value.lineno, code, hint=_field_hint(cls)
        )
    options = fields(cls)
    positional = [option.name for option in options if not option.kw_only]
    if len(value.args) > len(positional) or any(
        isinstance(item, ast.Starred) for item in value.args
    ):
        raise SourceRefusal(
            f"Use explicit arguments for {name}.",
            value.lineno,
            code,
            hint=f"Pass {name} fields by keyword.",
        )
    result = dict(zip(positional[: len(value.args)], value.args, strict=True))
    allowed = [option.name for option in options]
    for keyword in value.keywords:
        if keyword.arg is None or keyword.arg in result:
            raise SourceRefusal(
                f"Pass each {name} field once without unpacking.", keyword.lineno, code
            )
        if keyword.arg not in allowed:
            raise SourceRefusal(
                f"Unsupported field for {name}.",
                keyword.lineno,
                code,
                hint=_field_hint(cls),
            )
        result[keyword.arg] = keyword.value
    for option in options:
        if (
            option.default is MISSING
            and option.default_factory is MISSING
            and option.name not in result
        ):
            raise SourceRefusal(f"{name} requires {option.name}.", value.lineno, code)
    return result


def _data(value: ast.expr) -> JsonValue:
    if isinstance(value, ast.Dict):
        result: JsonObject = {}
        for key, item in zip(value.keys, value.values, strict=True):
            name = literal(key, value.lineno)
            if name in result:
                raise SourceRefusal("Use each JSON key once.", item.lineno)
            result[name] = _data(item)
        return result
    if isinstance(value, ast.List):
        return [_data(item) for item in value.elts]
    if isinstance(value, ast.Constant):
        scalar: object = value.value
        if isinstance(scalar, float) and not math.isfinite(scalar):
            raise SourceRefusal("Use a finite JSON number.", value.lineno)
        if scalar is None or isinstance(scalar, bool | int | float):
            return scalar
    if (
        isinstance(value, ast.UnaryOp)
        and isinstance(value.op, ast.USub)
        and isinstance(value.operand, ast.Constant)
    ):
        number = _data(value.operand)
        if type(number) is int or type(number) is float:
            return -number
    return literal(value, value.lineno)


def _bounded(value: JsonObject, line: int) -> JsonObject:
    try:
        return parse_json_object(value)
    except JsonShapeError:
        raise SourceRefusal(
            "Use finite JSON values within the size and nesting limits.", line
        ) from None


def _entries(value: ast.expr) -> list[ast.expr]:
    if not isinstance(value, ast.List):
        raise SourceRefusal("Supply a list of declarations.", value.lineno)
    return value.elts


def _strings(value: ast.expr) -> list[JsonValue]:
    return [literal(item, item.lineno) for item in _entries(value)]


def _keyword(name: str) -> str:
    first, *rest = name.rstrip("_").split("_")
    key = first + "".join(part.capitalize() for part in rest)
    if key in {
        "schema",
        "id",
        "ref",
        "defs",
        "anchor",
        "dynamicRef",
        "dynamicAnchor",
        "comment",
    }:
        return "$" + key
    return key


def _subschema(value: ast.expr) -> JsonObject | bool:
    if isinstance(value, ast.Constant) and isinstance(value.value, bool):
        return value.value
    return _schema(value)


def _properties(value: ast.expr, *, dependencies: bool) -> JsonObject:
    result: JsonObject = {}
    for item in _entries(value):
        args = config_fields(item, Dependency if dependencies else Property, "DSL016")
        name = literal(args["name"], item.lineno)
        if name in result:
            raise SourceRefusal("Declare each property once.", item.lineno)
        result[name] = (
            _strings(args["required"]) if dependencies else _subschema(args["schema"])
        )
    return result


def _schema(value: ast.expr) -> JsonObject:
    result: JsonObject = {}
    for field, item in config_fields(value, Schema, "DSL016").items():
        key = _keyword(field)
        if key in SINGLE_SCHEMAS:
            result[key] = _subschema(item)
        elif key in LISTED_SCHEMAS:
            result[key] = [_subschema(entry) for entry in _entries(item)]
        elif key in NAMED_SCHEMAS or key == "dependentRequired":
            result[key] = _properties(item, dependencies=key == "dependentRequired")
        elif key == "type":
            if isinstance(item, ast.List):
                result[key] = [choice(option, JsonType) for option in item.elts]
            else:
                result[key] = choice(item, JsonType)
        elif key == "required":
            result[key] = _strings(item)
        elif key in {"enum", "examples"}:
            result[key] = [_data(entry) for entry in _entries(item)]
        elif key in {"const", "default"} or isinstance(
            item, ast.Constant | ast.UnaryOp
        ):
            result[key] = _data(item)
        else:
            raise SourceRefusal("Use a literal schema field value.", item.lineno)
    return result


def workspace_options(options: dict[str, ast.expr]) -> JsonObject:
    return _bounded(
        {key: _data(item) for key, item in options.items()},
        next(iter(options.values())).lineno,
    )


def schema_object(value: ast.expr) -> JsonObject:
    return _bounded(_schema(value), value.lineno)


def _constructor(value: ast.expr, choices: tuple[type[Config], ...]) -> type[Config]:
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
        for cls in choices:
            if cls.__name__ == value.func.id:
                return cls
    raise SourceRefusal(
        "Choose one of " + ", ".join(cls.__name__ for cls in choices) + ".",
        value.lineno,
        "DSL003",
    )


def _projection(value: ast.expr) -> tuple[JsonObject, dict[str, int]]:
    spec: JsonObject = {}
    lines: dict[str, int] = {}
    for item in _entries(value):
        cls = _constructor(item, _PROJECTIONS)
        args = config_fields(item, cls)
        name = literal(args["name"], item.lineno)
        if name in spec:
            raise SourceRefusal(
                "Declare each project field once.", item.lineno, "DSL003"
            )
        lines[name] = item.lineno
        if cls is Copy:
            spec[name] = literal(args["path"], item.lineno)
        elif cls is Constant:
            spec[name] = {"literal": _data(args["value"])}
        else:
            spec[name] = {"coalesce": _strings(args["paths"])}
    return _bounded(spec, value.lineno), lines


def operation(value: ast.expr) -> tuple[str, JsonObject, dict[str, int]]:
    cls = _constructor(value, _OPERATIONS)
    args = config_fields(value, cls)
    spec: JsonObject
    if cls is Project:
        spec, lines = _projection(args["fields"])
        return "project", spec, lines
    spec = {
        key: choice(item, MergeMode, "DSL003")
        if key == "mode"
        else literal(item, item.lineno)
        for key, item in args.items()
    }
    if cls is Merge:
        return "merge", spec, {}
    spec["mode"] = "sets" if cls is CompareSets else "winner"
    return "compare", spec, {}
