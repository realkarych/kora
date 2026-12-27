from pathlib import Path

from kora.client.personal import PersonalStartupRefusal, classify_executable_error
from kora.ir.agent_workspace import PersonalHarness
from kora.plugins.harness.claude.personal import verify_claude
from kora.plugins.harness.claude.personal_stream import CLAUDE_VERSION
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION
from kora.plugins.harness.codex.personal import (
    PersonalTurnError,
    verify_codex,
    verify_codex_host,
)
from kora.plugins.harness.pi.personal import verify_pi
from kora.plugins.harness.pi.staged import PI_SUITE_VERSION

VERSIONS = {"codex": CODEX_VERSION, "pi": PI_SUITE_VERSION, "claude": CLAUDE_VERSION}


def check_binary(
    executable: Path, harness: PersonalHarness
) -> PersonalStartupRefusal | None:
    verify = {"pi": verify_pi, "codex": verify_codex, "claude": verify_claude}[harness]
    try:
        verify(executable)
    except PersonalTurnError:
        return PersonalStartupRefusal.BINARY_MISMATCH
    except OSError as error:
        return classify_executable_error(error)
    if harness == "codex":
        try:
            verify_codex_host(executable)
        except (OSError, PersonalTurnError):
            return PersonalStartupRefusal.CODEX_HOST
    return None
