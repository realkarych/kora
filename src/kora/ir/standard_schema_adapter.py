import re
from collections.abc import Callable, Generator, Iterator, Mapping
from fractions import Fraction
from typing import Never, Protocol, cast, get_args

from jsonschema import (
    Draft202012Validator,
    TypeChecker,
    ValidationError,
    _utils,
    validators,
)
from referencing import Registry, Resource, Specification
from referencing._core import Resolver
from referencing.jsonschema import DRAFT202012

from kora.ir.parameter_issue import MAX_EXPECTED_LENGTH, ParameterIssue, ParameterRule
from kora.ir.schema_keywords import SIMPLE_TYPES
from kora.ir.standard_schema_source import Sources
from kora.ir.standard_schema_values import View
from kora.ir.validation_diagnosis import (
    ValidationDiagnosis,
    ValidationRule,
    json_type,
    pointer_child,
)

ORDINALS: tuple[str, ...] = tuple(f"urn:kora:schema:{i}" for i in range(2048))
SPECIFICATION = cast("Specification[View]", DRAFT202012)
EQUAL = cast("Callable[[View, View], bool]", object.__getattribute__(_utils, "equal"))


class Engine(Protocol):
    def evolve(self, *, schema: View) -> "Engine": ...

    def iter_errors(self, instance: View) -> Generator[ValidationError, None, None]: ...


class Factory(Protocol):
    def __call__(
        self, schema: View, *, registry: Registry[View], _resolver: Resolver[View]
    ) -> Engine: ...


Handler = Callable[[Engine, View, View, View], Iterator[ValidationError]]


class Extend(Protocol):
    def __call__(
        self,
        validator: object,
        validators: Mapping[str, Handler],
        *,
        type_checker: TypeChecker,
    ) -> Factory: ...


_BOUNDS = {
    ParameterRule.MINIMUM: ">= ",
    ParameterRule.MAXIMUM: "<= ",
    ParameterRule.EXCLUSIVE_MINIMUM: "> ",
    ParameterRule.EXCLUSIVE_MAXIMUM: "< ",
    ParameterRule.MULTIPLE_OF: "multiple of ",
    ParameterRule.MIN_LENGTH: "length >= ",
    ParameterRule.MAX_LENGTH: "length <= ",
    ParameterRule.MIN_ITEMS: "items >= ",
    ParameterRule.MAX_ITEMS: "items <= ",
    ParameterRule.MIN_PROPERTIES: "properties >= ",
    ParameterRule.MAX_PROPERTIES: "properties <= ",
}
_EXPECTATIONS = {
    ParameterRule.REQUIRED: "required field",
    ParameterRule.ADDITIONAL_PROPERTIES: "no additional properties",
    ParameterRule.UNIQUE_ITEMS: "unique items",
    ParameterRule.ENUM: "one of the values allowed by params_schema",
    ParameterRule.CONST: "the constant value required by params_schema",
    ParameterRule.ANY_OF: "at least one matching schema",
    ParameterRule.ONE_OF: "exactly one matching schema",
}


def _expectation(rule: ParameterRule, argument: object) -> str | None:
    if rule is ParameterRule.TYPE:
        types = cast("list[object]", argument) if type(argument) is list else [argument]
        names = [name for name in types if type(name) is str and name in SIMPLE_TYPES]
        return " or ".join(names) if names and len(names) == len(types) else None
    if rule in _BOUNDS and type(argument) in (int, Fraction):
        number = (
            repr(float(argument)) if isinstance(argument, Fraction) else str(argument)
        )
        expected = _BOUNDS[rule] + number
        return expected if len(expected) <= MAX_EXPECTED_LENGTH else None
    return _EXPECTATIONS.get(rule)


def _output_path(error: ValidationError, rule: ParameterRule) -> str:
    path = ""
    schema = iter(error.schema_path)
    positions = iter(error.path)
    for key in schema:
        if key == "properties":
            field = next(schema, None)
            if not isinstance(field, str) or field != next(positions, None):
                return path
        elif key in ("items", "prefixItems"):
            index = next(positions, None)
            if type(index) is not int or not 0 <= index <= 999999:
                return path
            if key == "prefixItems" and next(schema, None) != index:
                return path
            field = str(index)
        elif key in (
            "additionalProperties",
            "propertyNames",
            "patternProperties",
            "unevaluatedProperties",
            "contains",
            "unevaluatedItems",
        ):
            return path
        elif key == "dependentSchemas":
            next(schema, None)
            continue
        else:
            continue
        child = pointer_child(path, field)
        if child is None:
            return path
        path = child
    if rule is ParameterRule.REQUIRED and next(positions, None) is None:
        required = cast("list[str]", error.validator_value)
        record = cast("dict[str, View]", error.instance)
        missing = next((key for key in required if key not in record), None)
        if missing is not None:
            return pointer_child(path, missing) or path
    return path


def _output_issue(error: ValidationError, rule: ParameterRule) -> ParameterIssue:
    name = rule.value
    code = (
        cast(ValidationRule, name)
        if name in get_args(ValidationRule)
        else "schema_mismatch"
    )
    argument: object = error.validator_value
    actual = None if rule is ParameterRule.REQUIRED else json_type(error.instance)
    expected = None
    if (
        rule is ParameterRule.TYPE
        and isinstance(argument, str)
        and argument in SIMPLE_TYPES
    ):
        expected = argument
    elif rule in _BOUNDS and actual and type(argument) in (int, Fraction):
        number = (
            repr(float(argument)) if isinstance(argument, Fraction) else str(argument)
        )
        description = f"{actual} ({name} {number})"
        if len(description) <= MAX_EXPECTED_LENGTH:
            expected = description
    diagnosis = ValidationDiagnosis(
        stage="schema",
        rule=code,
        instance_path=_output_path(error, rule),
        expected=expected,
        actual=actual,
    )
    return ParameterIssue("output", rule, diagnosis=diagnosis)


def _schema_issue(error: ValidationError, *, output: bool) -> ParameterIssue:
    keyword: object = error.validator
    try:
        rule = ParameterRule(keyword)
    except ValueError:
        rule = ParameterRule.SCHEMA
    if output:
        return _output_issue(error, rule)
    path = "params"
    schema = iter(error.schema_path)
    positions = iter(error.path)
    for key in schema:
        if key == "properties":
            field = next(schema, None)
            if not isinstance(field, str) or not re.fullmatch(
                r"[A-Za-z_][A-Za-z0-9_]{0,63}", field
            ):
                break
            if field != next(positions, None):
                break
            suffix = "." + field
        elif key in ("items", "prefixItems"):
            index = next(positions, None)
            if type(index) is not int or not 0 <= index <= 999999:
                break
            suffix = f"[{index}]"
        elif key in ("additionalProperties", "propertyNames"):
            break
        elif key == "dependentSchemas":
            next(schema, None)
            continue
        else:
            continue
        if len(path) + len(suffix) > 256:
            break
        path += suffix
    else:
        if rule is ParameterRule.REQUIRED:
            required = cast("list[str]", error.validator_value)
            record = cast("dict[str, View]", error.instance)
            missing = next((field for field in required if field not in record), None)
            if (
                missing
                and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", missing)
                and len(path) + len(missing) < 256
            ):
                path += "." + missing
    expected = _expectation(rule, error.validator_value)
    if rule is ParameterRule.ADDITIONAL_PROPERTIES:
        schema_object = cast("dict[str, View]", error.schema)
        properties = schema_object.get("properties")
        if isinstance(properties, dict) and properties:
            names = "allowed properties: " + ", ".join(sorted(properties))
            if (
                len(names) <= MAX_EXPECTED_LENGTH
                and names.isascii()
                and names.isprintable()
            ):
                expected = names
    return ParameterIssue(path, rule, expected)


def boolean_decision(
    engine: Engine,
    instance: View,
    issues: list[ParameterIssue] | None = None,
    *,
    output: bool = False,
) -> bool:
    errors = engine.iter_errors(instance)
    try:
        error = next(errors, None)
        if error is not None and issues is not None:
            issues.append(_schema_issue(error, output=output))
        return error is None
    finally:
        errors.close()


def any_of(
    engine: Engine, argument: View, instance: View, _schema: View
) -> Iterator[ValidationError]:
    for schema in cast("list[View]", argument):
        if boolean_decision(engine.evolve(schema=schema), instance):
            return
    yield ValidationError("schema mismatch")


def one_of(
    engine: Engine, argument: View, instance: View, _schema: View
) -> Iterator[ValidationError]:
    matched = 0
    for schema in cast("list[View]", argument):
        matched += boolean_decision(engine.evolve(schema=schema), instance)
        if matched == 2:
            break
    if matched != 1:
        yield ValidationError("schema mismatch")


def unique_items(
    _engine: Engine, argument: View, instance: View, _schema: View
) -> Iterator[ValidationError]:
    if argument is True and type(instance) is list:
        for index, item in enumerate(instance):
            for previous in range(index):
                if EQUAL(item, instance[previous]):
                    yield ValidationError("schema mismatch")
                    return


def is_number(_checker: TypeChecker, instance: object) -> bool:
    return type(instance) is int or type(instance) is Fraction


def is_integer(_checker: TypeChecker, instance: object) -> bool:
    return type(instance) is int or (
        type(instance) is Fraction and instance.denominator == 1
    )


CHECKER = (
    cast("TypeChecker", Draft202012Validator.TYPE_CHECKER)
    .redefine("number", is_number)
    .redefine("integer", is_integer)
)
ENGINE: Factory = cast("Extend", object.__getattribute__(validators, "extend"))(
    Draft202012Validator,
    {"anyOf": any_of, "oneOf": one_of, "uniqueItems": unique_items},
    type_checker=CHECKER,
)


def numerical_view(value: object) -> View:
    if type(value) is float:
        return Fraction(repr(value))
    if type(value) is list:
        return [numerical_view(item) for item in cast("list[object]", value)]
    if type(value) is dict:
        return {
            key: numerical_view(item)
            for key, item in cast("dict[str, object]", value).items()
        }
    return cast("None | bool | int | str", value)


def schema_views(source: object, sources: Sources) -> list[View]:
    normalized = cast("dict[str, View]", numerical_view(source))
    documents = cast("list[dict[str, View]]", normalized["documents"])
    views: list[View] = []
    for index, site in enumerate(sources.sites):
        if site.parent < 0:
            view = documents[site.document]["schema"]
        else:
            view = cast("dict[str, View]", views[site.parent])[site.keyword]
            if type(site.segment) is str:
                view = cast("dict[str, View]", view)[site.segment]
            elif type(site.segment) is int:
                view = cast("list[View]", view)[site.segment]
        if type(view) is dict:
            for marker in ("$schema", "$id", "$anchor", "$dynamicAnchor"):
                view.pop(marker, None)
            for keyword in ("$ref", "$dynamicRef"):
                if keyword in view:
                    view[keyword] = ORDINALS[sources.references[index, keyword]]
        views.append(view)
    return views


def refuse_retrieval(uri: str) -> Never:
    raise RuntimeError("schema registry retrieval unavailable")


def evaluate(
    value: object,
    source: object,
    sources: Sources,
    issues: list[ParameterIssue] | None = None,
    *,
    output: bool = False,
) -> bool:
    view = numerical_view(value)
    schemas = schema_views(source, sources)
    registry = Registry[View](retrieve=refuse_retrieval).with_resources(
        (ORDINALS[index], Resource(schema, SPECIFICATION))
        for index, schema in enumerate(schemas)
    )
    for root in sources.roots():
        engine = ENGINE(
            schemas[root],
            registry=registry,
            _resolver=registry.resolver(ORDINALS[root]),
        )
        if not boolean_decision(engine, view, issues, output=output):
            return False
    return True
