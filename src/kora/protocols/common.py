from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Literal, Protocol

from pydantic import PlainValidator
from pydantic_core import PydanticCustomError

from kora.ir.json import JsonObject, JsonObjectField, parsed_or_none
from kora.observability import ComponentLogger
from kora.observability.policy import CONTEXT_IDENTIFIER
from kora.protocols.activity import ActivityReporter
from kora.protocols.boundary import BoundaryModel as BoundaryModel
from kora.protocols.deadlines import ExecutionDeadline
from kora.protocols.secret_value import SecretAdmission, SecretScope, SecretValue
from kora.protocols.time import Clock


class SecretResolver(Protocol):
    async def resolve(self, reference: str, scope: SecretScope) -> SecretValue: ...


class ProviderProtocol(Protocol):
    name: str
    config_schema: JsonObject

    def capabilities(self) -> object: ...


def is_identifier(value: object) -> bool:
    return isinstance(value, str) and CONTEXT_IDENTIFIER.match(value) is not None


def is_optional_identifier(value: object) -> bool:
    return value is None or is_identifier(value)


PhysicalPolicyKey = tuple[int, int, int]


@dataclass(frozen=True, repr=False, slots=True)
class PolicyPathEvidence:
    lexical: str
    resolved: str
    key: PhysicalPolicyKey
    absent_leaf: str | None


PolicyFileEvidence = PolicyPathEvidence | Literal["by_name"]
PolicyFileObserver = Callable[[object, PolicyFileEvidence], None]
FileStopBinding = Callable[[Callable[[], None]], Callable[[], None]]


@dataclass(frozen=True)
class ProtocolContext:
    namespace_id: str
    run_id: str | None
    attempt_id: str | None
    logger: ComponentLogger
    secrets: SecretResolver | None
    secret_admission: SecretAdmission | None
    request_digest: str | None
    deadline: ExecutionDeadline | None
    clock: Clock
    activity: ActivityReporter
    file_policy_observer: PolicyFileObserver | None = field(
        default=None, init=False, repr=False, compare=False
    )

    def with_file_policy(self, observer: PolicyFileObserver) -> "ProtocolContext":
        context = replace(self)
        object.__setattr__(context, "file_policy_observer", observer)
        return context

    def __post_init__(self) -> None:
        if not is_identifier(self.namespace_id):
            raise ValueError("namespace_id is a bounded identifier")
        for name in ("run_id", "attempt_id", "request_digest"):
            if not is_optional_identifier(getattr(self, name)):
                raise ValueError(f"{name} is None or a bounded identifier")


@dataclass(frozen=True)
class Pending:
    issue: int


def budgeted_object(
    limit: int, refusal: Callable[[], PydanticCustomError]
) -> PlainValidator:
    def check(value: object) -> JsonObjectField:
        parsed = parsed_or_none(value, limit)
        if parsed is None:
            raise refusal()
        return JsonObjectField(parsed)

    return PlainValidator(check)
