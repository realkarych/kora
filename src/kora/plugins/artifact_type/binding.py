from abc import ABC, abstractmethod
from copy import deepcopy
from typing import ClassVar, Generic, Literal, TypeVar, cast

from kora.ir import ContractViolation
from kora.ir.data import detach_ir_data
from kora.ir.json import JsonObject, JsonValue
from kora.ir.schema_catalogue import builtin_schema
from kora.observability import CATALOG, EventSpec, FieldKind, Level
from kora.protocols.artifact_type import (
    ArtifactTypeCapabilities,
    BuiltinArtifactTypeBinding,
)
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError

Payload = TypeVar("Payload")
Operation = Literal["validate", "digest_fields", "summary"]


def matches_fixed(value: object, expected: JsonValue) -> bool:
    if type(value) is not type(expected):
        return False
    if type(expected) is dict:
        supplied = cast("dict[object, object]", value)
        target = cast("JsonObject", expected)
        if len(supplied) != len(target):
            return False
        if any(type(name) is not str for name in supplied):
            return False
        return all(
            name in supplied and matches_fixed(supplied[name], item)
            for name, item in target.items()
        )
    if type(expected) is list:
        supplied_items = cast("list[object]", value)
        target_items = cast("list[JsonValue]", expected)
        return len(supplied_items) == len(target_items) and all(
            matches_fixed(supplied_items[index], item)
            for index, item in enumerate(target_items)
        )
    return value == expected


def configuration_schema() -> JsonObject:
    return {"type": "object", "additionalProperties": False}


def outcome_event(component: str) -> EventSpec:
    return CATALOG.register(
        EventSpec(
            f"{component}.outcome",
            CATALOG.register_component(component),
            Level.DEBUG,
            "an artifact type operation completed",
            {
                "operation": FieldKind.STRING,
                "outcome": FieldKind.STRING,
                "reason": FieldKind.STRING,
                "violations": FieldKind.INTEGER,
            },
        )
    )


def binding_error(rule: str) -> KoraProtocolError:
    return KoraProtocolError(
        "artifact_type_binding_incompatible",
        "the artifact type binding is incompatible",
        False,
        {"rule": rule},
    )


class BuiltinArtifactType(ABC, Generic[Payload]):
    name: str
    parent: str | None = None
    _outcome: ClassVar[EventSpec]

    def __init__(
        self, configuration: JsonObject, binding: BuiltinArtifactTypeBinding
    ) -> None:
        if type(configuration) is not dict or configuration:
            raise KoraProtocolError(
                "artifact_type_configuration_invalid",
                "the artifact type configuration is invalid",
                False,
                {"rule": "closed_empty_object"},
            )
        if type(binding) is not BuiltinArtifactTypeBinding:
            raise binding_error("binding")
        if type(binding.name) is not str or binding.name != self.name:
            raise binding_error("name")
        if binding.parent is not None:
            raise binding_error("parent")
        catalogued = builtin_schema(self.name, "1")
        if catalogued is None:
            raise RuntimeError(f"the built-in {self.name} schema is unavailable")
        schema = cast("JsonObject", detach_ir_data(catalogued))
        if not matches_fixed(binding.schema, schema):
            raise binding_error("schema")
        if not matches_fixed(binding.revision_descriptor, self._descriptor()):
            raise binding_error("revision_descriptor")
        self._schema = schema
        self.config_schema = configuration_schema()

    @staticmethod
    @abstractmethod
    def _descriptor() -> JsonObject: ...

    @staticmethod
    @abstractmethod
    def _parse(payload: JsonValue) -> Payload | ContractViolation: ...

    @property
    def schema(self) -> JsonObject:
        return deepcopy(self._schema)

    def capabilities(self) -> ArtifactTypeCapabilities:
        return ArtifactTypeCapabilities()

    def _checked(
        self, payload: JsonValue, ctx: ProtocolContext, operation: Operation
    ) -> Payload | ContractViolation:
        outcome = self._parse(payload)
        refused = isinstance(outcome, ContractViolation)
        ctx.logger.emit(
            self._outcome,
            operation=operation,
            outcome="refused" if refused else "accepted",
            reason=outcome.code if refused else "valid",
            violations=1 if refused else 0,
        )
        return outcome

    def validate(
        self, payload: JsonValue, ctx: ProtocolContext
    ) -> list[ContractViolation]:
        outcome = self._checked(payload, ctx, "validate")
        return [outcome] if isinstance(outcome, ContractViolation) else []

    def _extract(
        self, payload: JsonValue, ctx: ProtocolContext, operation: Operation
    ) -> Payload:
        outcome = self._checked(payload, ctx, operation)
        if isinstance(outcome, ContractViolation):
            raise KoraProtocolError(
                "artifact_type_payload_invalid",
                "the artifact type payload is invalid",
                False,
                {"violation": outcome.code},
            )
        return outcome

    def digest_fields(self, payload: JsonValue, ctx: ProtocolContext) -> list[str]:
        self._extract(payload, ctx, "digest_fields")
        return [""]
