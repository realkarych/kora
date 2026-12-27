import re
from dataclasses import dataclass, field
from enum import StrEnum

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import TypeAdapter

from kora.ir.contracts import SCHEMA_DIALECT
from kora.ir.json import JsonObject, parse_json_object
from kora.ir.scalars import Digest, SecretRef
from kora.ir.schema_locations import Location, schema_sites
from kora.protocols.metadata import is_provider_name, is_version

_NUMBER = r"(?:0|[1-9][0-9]*)"
_PRE = rf"(?:{_NUMBER}|[0-9]*[A-Za-z-][A-Za-z0-9-]*)"
_SEMVER = re.compile(
    rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}(?:-{_PRE}(?:\.{_PRE})*)?"
    r"(?:\+[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*)?"
)
_DIGEST: TypeAdapter[str] = TypeAdapter(Digest)
_SECRET: TypeAdapter[str] = TypeAdapter(SecretRef)
_KEYWORDS = frozenset(
    {
        "$schema",
        "type",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "minItems",
        "maxItems",
        "minLength",
        "maxLength",
        "enum",
        "const",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "title",
        "description",
    }
)


class StepEffect(StrEnum):
    READ_ONLY = "read_only"
    IDEMPOTENT_WRITE = "idempotent_write"
    NON_IDEMPOTENT_WRITE = "non_idempotent_write"


class StepError(StrEnum):
    INPUT_INVALID = "input_invalid"
    STEP_FAILED = "step_failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    STEP_UNAVAILABLE = "step_unavailable"
    OUTPUT_INVALID = "output_invalid"


@dataclass(frozen=True, slots=True)
class StepPin:
    name: str
    version: str
    digest: str

    def __post_init__(self) -> None:
        if not is_provider_name(self.name) or self.name == "fake":
            raise ValueError("invalid step name")
        if not is_version(self.version) or not _SEMVER.fullmatch(self.version):
            raise ValueError("invalid step version")
        _DIGEST.validate_python(self.digest)


def _closed_schema(value: JsonObject) -> JsonObject:
    root = parse_json_object(value)
    if root.get("type") != "object":
        raise ValueError("step schemas describe objects")
    try:
        Draft202012Validator.check_schema(root)
    except SchemaError:
        raise ValueError("invalid step schema") from None
    for schema, _ in schema_sites(root, Location(())):
        if schema is False:
            continue
        if schema is True or not schema.keys() <= _KEYWORDS:
            raise ValueError("unsupported step schema")
        if schema.get("$schema", SCHEMA_DIALECT) != SCHEMA_DIALECT:
            raise ValueError("unsupported step schema dialect")
        kind = schema.get("type")
        if not isinstance(kind, str):
            raise ValueError("step fields require a type")
        if kind == "object" and schema.get("additionalProperties") is not False:
            raise ValueError("open step object")
        if kind == "array" and "items" not in schema:
            raise ValueError("untyped step array")
    return root


@dataclass(frozen=True, slots=True)
class StepContract:
    pin: StepPin
    input_schema: JsonObject
    output_schema: JsonObject
    effect: StepEffect
    capabilities: frozenset[str] = frozenset()
    allowed_secrets: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if type(self.pin) is not StepPin or type(self.effect) is not StepEffect:
            raise ValueError("invalid step identity or effect")
        if type(self.capabilities) is not frozenset or not all(
            is_provider_name(name) for name in self.capabilities
        ):
            raise ValueError("invalid step capabilities")
        if (
            type(self.allowed_secrets) is not frozenset
            or len(self.allowed_secrets) > 32
        ):
            raise ValueError("invalid step secrets")
        for reference in self.allowed_secrets:
            _SECRET.validate_python(reference)
            parts = reference.removeprefix("secret://").split("/")
            if len(reference) > 256 or set(parts) & {"", ".", ".."}:
                raise ValueError("invalid step secret reference")
        object.__setattr__(self, "input_schema", _closed_schema(self.input_schema))
        object.__setattr__(self, "output_schema", _closed_schema(self.output_schema))


@dataclass(frozen=True, slots=True)
class StepAttempt:
    pin: StepPin
    effect: StepEffect
    step_idempotency_key: str
    number: int
    error: StepError | None

    @property
    def requires_review(self) -> bool:
        return self.effect is StepEffect.NON_IDEMPOTENT_WRITE and self.error is not None


@dataclass(frozen=True, slots=True)
class StepResult:
    error: StepError | None
    attempts: tuple[StepAttempt, ...] = ()
    output: JsonObject | None = field(default=None, repr=False)
