from types import MappingProxyType
from typing import Final, Literal, TypeGuard

from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION
from kora.plugins.harness.pi.staged import PI_SUITE_VERSION

TeamHarness = Literal["codex", "pi"]

TEAM_HARNESS_VERSIONS: Final[MappingProxyType[TeamHarness, str]] = MappingProxyType(
    {"codex": CODEX_VERSION, "pi": PI_SUITE_VERSION}
)


def supported_team_harness(name: str) -> TypeGuard[TeamHarness]:
    return name in TEAM_HARNESS_VERSIONS
