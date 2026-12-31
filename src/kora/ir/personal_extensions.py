import re
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from kora.ir.json import JsonObject, JsonObjectField
from kora.ir.standard_schema_policy import SchemaDomain, domain_limits
from kora.ir.standard_schema_validation import validate_standard_schema
from kora.ir.transforms import InvalidTransform

Alias = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
EXTENSIONS = ("step", "wait", "evaluate", "publish", "state_filter", "discover")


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


class Discovery(Extension):
    kind: Literal["discover"]
    extensions: list[Annotated[str, Field(pattern=r"^\.[a-z0-9]{1,8}$")]] = Field(
        min_length=1, max_length=16
    )


class StateFilter(Extension):
    kind: Literal["state_filter"]
    state_key: Alias
    key: Alias = "id"


class Signal(Extension):
    kind: Literal["wait"]
    event: Alias
    timeout_seconds: int = Field(ge=1, le=31536000)


class PublicationSpec(Extension):
    kind: Literal["publish"]
    destination: Annotated[
        str,
        Field(
            pattern=r"^(github|github_issue|gitlab|confluence|telegram):[a-z][a-z0-9_]{0,31}$"
        ),
    ]

    mode: Literal["dry_run", "live"] = "dry_run"
    dedup_key: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.:/-]{0,127}$"
    )
    on_existing: Literal["reuse", "skip", "fail"] = "reuse"
    labels: list[Annotated[str, Field(min_length=1, max_length=50)]] | None = Field(
        default=None, max_length=16
    )
    notify_inbox: bool = False
    notify_mentions: (
        list[
            Annotated[
                str, Field(pattern=r"^[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?$")
            ]
        ]
        | None
    ) = Field(default=None, max_length=8)

    @model_validator(mode="after")
    def validate_options(self) -> Self:
        if (self.labels or self.notify_mentions) and not self.destination.startswith(
            "github_issue:"
        ):
            raise ValueError("Issue options require a GitHub issue destination.")
        for values in (self.labels or [], self.notify_mentions or []):
            if len(set(item.casefold() for item in values)) != len(values):
                raise ValueError("Duplicate publication option.")
        if any(
            not item.isprintable()
            or item.strip() != item
            or "\\" in item
            or any(part in (".", "..") for part in item.split("/"))
            for item in self.labels or []
        ):
            raise ValueError("Invalid label.")
        if any("--" in user for user in self.notify_mentions or []):
            raise ValueError("Invalid GitHub login.")
        if (
            self.dedup_key
            and self.dedup_key.startswith("inputs.")
            and not re.fullmatch(
                r"inputs[.][a-z][a-z0-9_]*(?:[.][a-zA-Z_][a-zA-Z0-9_]*)+",
                self.dedup_key,
            )
        ):
            raise ValueError("Invalid deduplication path.")
        return self


PersonalExtension = (
    WorkerStep | Evaluator | Signal | PublicationSpec | StateFilter | Discovery
)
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
