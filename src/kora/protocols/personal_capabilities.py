from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from kora.ir.agent_workspace import PersonalHarness


@dataclass(frozen=True, slots=True, repr=False)
class CapabilityRequirements:
    plugins: tuple[str, ...] = ()
    mcp_servers: tuple[str, ...] = ()
    media_tools: tuple[str, ...] = ()


NO_REQUIREMENTS = CapabilityRequirements()


@dataclass(frozen=True, slots=True)
class CapabilityReport:
    plugins: int = 0
    mcp_servers: int = 0
    media_tools: tuple[str, ...] = ()
    missing_plugins: int = 0
    missing_mcp_servers: int = 0
    missing_media_tools: int = 0
    invalid_config: bool = False

    @property
    def failure(self) -> str | None:
        if self.invalid_config:
            return "personal_capability_config_invalid"
        if self.missing_plugins or self.missing_mcp_servers or self.missing_media_tools:
            return "personal_capability_missing"
        return None


class CapabilityProbe(Protocol):
    def __call__(
        self,
        harness: PersonalHarness,
        environment: Mapping[str, str],
        requirements: CapabilityRequirements = NO_REQUIREMENTS,
    ) -> CapabilityReport: ...
