from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from kora.ir.json import JsonObject, JsonObjectField
from kora.ir.standard_schema_policy import SchemaDomain, domain_limits
from kora.ir.standard_schema_validation import validate_standard_schema
from kora.ir.transforms import InvalidTransform

Alias = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
EXTENSIONS = ("step", "wait", "evaluate", "publish")


class Extension(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    output_schema: JsonObjectField


class Module(Extension):
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class WorkerStep(Module):
    kind: Literal["step"]
    effect: Literal["read_only", "idempotent_write", "non_idempotent_write"]
    secrets: list[Alias] = Field(max_length=8)


class Evaluator(Module):
    kind: Literal["evaluate"]


class Signal(Extension):
    kind: Literal["wait"]
    event: Alias
    timeout_seconds: int = Field(ge=1, le=31536000)


class SimulationSpec(Extension):
    kind: Literal["publish"]
    destination: Annotated[
        str,
        Field(pattern=r"^(github|gitlab|confluence|telegram):[a-z][a-z0-9_]{0,31}$"),
    ]


PersonalExtension = WorkerStep | Evaluator | Signal | SimulationSpec
_SPEC = TypeAdapter(Annotated[PersonalExtension, Field(discriminator="kind")])


def extension_spec(op: str, spec: JsonObject) -> PersonalExtension:
    try:
        value = _SPEC.validate_python(spec)
    except ValidationError:
        raise InvalidTransform(
            "Check extension arguments, pin and output schema."
        ) from None
    if (
        value.kind != op
        or isinstance(value, WorkerStep)
        and len(set(value.secrets)) != len(value.secrets)
    ):
        raise InvalidTransform("Check the extension kind and secret aliases.")
    return value


def valid_extension_output(spec: PersonalExtension, value: JsonObject) -> bool:
    source: JsonObject = {
        "documents": [{"name": None, "schema": dict(spec.output_schema)}],
        "constraints": [0],
        "metadata": {},
    }
    domain = SchemaDomain.OUTPUT
    policy = {"policy": domain.value, "parameters": domain_limits(domain)}
    return validate_standard_schema(
        value, source, domain, policy
    ).outcome == "valid" and (
        not isinstance(spec, Evaluator)
        or value.get("outcome") in ("pass", "fail", "incomplete", "error")
    )
