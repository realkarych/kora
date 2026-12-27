from types import MappingProxyType
from typing import Final, TypeGuard

from kora.ir.agent_workspace import PersonalHarness
from kora.plugins.harness.claude.personal_stream import CLAUDE_VERSION
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION
from kora.plugins.harness.pi.staged import PI_SUITE_VERSION

TeamHarness = PersonalHarness

TEAM_HARNESS_VERSIONS: Final[MappingProxyType[TeamHarness, str]] = MappingProxyType(
    {"claude": CLAUDE_VERSION, "codex": CODEX_VERSION, "pi": PI_SUITE_VERSION}
)


def supported_team_harness(name: str) -> TypeGuard[TeamHarness]:
    return name in TEAM_HARNESS_VERSIONS
