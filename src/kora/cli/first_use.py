import os
import shutil
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from kora.client.personal import (
    AGENT_HINTS,
    STATE_VARIABLE,
    executable_refusal,
    personal_directory,
)
from kora.client.personal import PersonalStartupRefusal as Refusal
from kora.client.settings import (
    CA_BUNDLE_VARIABLE,
    CLI_CREDENTIAL_VARIABLE,
    MCP_CREDENTIAL_VARIABLE,
    NAMESPACE_VARIABLE,
    URL_VARIABLE,
)
from kora.ir.agent_workspace import PersonalHarness

CLAUDE = "KORA_PERSONAL_CLAUDE"
CLAUDE_VERSION = "2.1.302"
CODEX = "KORA_PERSONAL_CODEX"
PI = "KORA_PERSONAL_PI"
CODEX_VERSION = "0.179.0"
PI_VERSION = "1.10.0"
REMOTE = {
    URL_VARIABLE,
    CLI_CREDENTIAL_VARIABLE,
    CA_BUNDLE_VARIABLE,
    MCP_CREDENTIAL_VARIABLE,
}
PLATFORM_HINT = "The personal service requires macOS on Apple silicon."
REMOTE_HINT = (
    "For personal use, unset KORA_URL, KORA_TOKEN, KORA_CA_BUNDLE and KORA_MCP_TOKEN "
    "and use the default namespace."
)
CONFLICT = "Select only one personal harness, Claude Code, Pi or Codex."
VARIABLES: dict[PersonalHarness, str] = {"claude": CLAUDE, "codex": CODEX, "pi": PI}
VERSIONS: dict[PersonalHarness, str] = {
    "claude": CLAUDE_VERSION,
    "codex": CODEX_VERSION,
    "pi": PI_VERSION,
}
EXECUTABLE_ISSUES = {
    Refusal.EXECUTABLE_MISSING: "executable is missing.",
    Refusal.EXECUTABLE_SYMLINK: "path is a symlink. Use realpath.",
    Refusal.EXECUTABLE_RELATIVE: "path must be absolute.",
    Refusal.EXECUTABLE_NOT_FILE: "path is not a regular file.",
    Refusal.EXECUTABLE_PERMISSION_DENIED: "executable access denied.",
    Refusal.BINARY_MISMATCH: "binary mismatch. Wrappers and other builds are refused.",
    Refusal.OS_ERROR: "executable verification failed.",
}
BinaryCheck = Callable[[Path, PersonalHarness], Refusal | None]


def local_only(environment: Mapping[str, str]) -> bool:
    return (
        not REMOTE.intersection(environment)
        and environment.get(NAMESPACE_VARIABLE, "default") == "default"
    )


def default_profile(environment: Mapping[str, str]) -> Mapping[str, str]:
    if STATE_VARIABLE in environment or not local_only(environment):
        return environment
    try:
        directory = personal_directory(environment)
    except ValueError:
        return environment
    return {**environment, STATE_VARIABLE: str(directory)}


@dataclass(frozen=True, slots=True)
class Harness:
    name: PersonalHarness
    explicit: str | None = None

    @property
    def version(self) -> str:
        return VERSIONS[self.name]

    @property
    def location(self) -> str:
        return f".local/share/kora/{self.name}/{self.version}/{self.name}"

    @property
    def login(self) -> str:
        if self.name == "claude":
            return (
                "Kora has not checked your Claude subscription. "
                "Sign in separately with claude auth login."
            )
        arguments = "auth login openai-codex" if self.name == "pi" else "login"
        return (
            "Kora has not checked your ChatGPT login. Sign in separately with "
            "the pinned executable. For kora install-agent installations, run\n"
            f'  "$HOME/{self.location}" {arguments}'
        )

    def hint(self, reason: Refusal) -> str:
        if reason in AGENT_HINTS:
            return AGENT_HINTS[reason]
        issue = EXECUTABLE_ISSUES[reason]
        name = self.name.title()
        if self.name == "claude":
            return (
                f"Claude Code {issue} Use native Claude Code {self.version} "
                "for Apple silicon. "
                f"Put claude on PATH or set {CLAUDE} to its absolute path."
            )
        selector = PI if self.name == "pi" else f"--codex or {CODEX}"
        return (
            f"{name} {issue} Use native {name} {self.version} for Apple silicon. "
            f"Run kora install-agent {self.name} to install it at "
            f"$HOME/{self.location}, or set {selector} to its absolute path."
        )

    def candidates(self, environment: Mapping[str, str]) -> Iterator[str]:
        if self.explicit is not None:
            yield self.explicit
            return
        home = Path(environment.get("HOME", ""))
        if home.is_absolute():
            native = home / self.location
            yield str(native)
            if self.name == "codex":
                yield str(native.with_name("codex-aarch64-apple-darwin"))
        found = shutil.which(self.name, path=environment.get("PATH", os.defpath))
        if found:
            yield os.path.realpath(found)

    def discover(
        self, environment: Mapping[str, str], check: BinaryCheck | None
    ) -> str | Refusal:
        problem = Refusal.EXECUTABLE_MISSING
        for path in self.candidates(environment):
            reason = executable_refusal(path) if path else Refusal.EXECUTABLE_MISSING
            if reason is None and check is not None:
                reason = check(Path(path), self.name)
            if reason is None:
                return path
            if problem is Refusal.EXECUTABLE_MISSING:
                problem = reason
        return problem


def select_harness(
    environment: Mapping[str, str],
    codex: str | None,
    pi: bool,
    claude: bool = False,
    *,
    default: PersonalHarness = "codex",
) -> Harness | None:
    selected: set[PersonalHarness] = {
        name for name, key in VARIABLES.items() if key in environment
    }
    if codex is not None:
        selected.add("codex")
    if pi:
        selected.add("pi")
    if claude:
        selected.add("claude")
    if len(selected) > 1:
        return None
    name = selected.pop() if selected else default
    return Harness(
        name, codex if codex is not None else environment.get(VARIABLES[name])
    )
