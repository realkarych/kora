from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Protocol

from kora.ir.json import JsonObject
from kora.protocols.metadata import parse_config_schema
from kora.protocols.policy import Policy


class InstalledPolicy(Policy, Protocol):
    deployment_schema: JsonObject


@dataclass(frozen=True, eq=False)
class PolicyFactory(ABC):
    rule_schema: JsonObject = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "rule_schema", parse_config_schema(self.rule_schema))

    @abstractmethod
    def __call__(self, configuration: JsonObject) -> InstalledPolicy: ...
