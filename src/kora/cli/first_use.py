import os
import shutil
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from kora.client.personal import (
    AGENT_HINTS,
    MANAGED,
    PRIMARY,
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
PLATFORM_HINT = "The personal service requires macOS or Linux."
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
    Refusal.EXECUTABLE_SYMLINK: "path contains a symlink loop.",
    Refusal.EXECUTABLE_RELATIVE: "path must be absolute.",
    Refusal.EXECUTABLE_NOT_FILE: "path is not a regular file.",
    Refusal.EXECUTABLE_EMPTY: "executable is empty.",
    Refusal.EXECUTABLE_PERMISSION_DENIED: "executable access denied.",
    Refusal.BINARY_MISMATCH: "binary mismatch.",
    Refusal.OS_ERROR: "executable verification failed.",
}
ORDER: tuple[PersonalHarness, ...] = ("codex", "claude", "pi")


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
    automatic: bool = False

    @property
    def version(self) -> str:
        return VERSIONS[self.name]

    @property
    def location(self) -> str:
        return f".local/share/kora/{self.name}/{self.version}/{self.name}"

    @property
    def login_command(self) -> str:
        arguments = {
            "claude": "auth login",
            "codex": "login",
            "pi": "auth login openai-codex",
        }
        return f'"$HOME/{self.location}" {arguments[self.name]}'

    @property
    def login(self) -> str:
        account = "Claude subscription" if self.name == "claude" else "ChatGPT login"
        return (
            f"Kora has not checked your {account}. Sign in separately with "
            f"your {self.name} executable."
        )

    def hint(self, reason: Refusal) -> str:
        if reason in AGENT_HINTS:
            return AGENT_HINTS[reason]
        name = "Claude Code" if self.name == "claude" else self.name.title()
        return (
            f"{name} {EXECUTABLE_ISSUES[reason]} Check PATH or set "
            f"--{self.name} or {VARIABLES[self.name]} to an executable path."
        )

    def candidates(self, environment: Mapping[str, str]) -> Iterator[str]:
        if self.explicit is not None:
            yield str(Path(self.explicit).absolute()) if self.explicit else ""
            return
        found = shutil.which(self.name, path=environment.get("PATH", os.defpath))
        if found:
            yield str(Path(found).absolute())
        home = Path(environment.get("HOME", ""))
        if home.is_absolute():
            native = home / self.location
            yield str(native)
            if self.name == "codex":
                yield str(native.with_name("codex-aarch64-apple-darwin"))

    def discover(self, environment: Mapping[str, str]) -> str | Refusal:
        problem = Refusal.EXECUTABLE_MISSING
        for path in self.candidates(environment):
            reason = executable_refusal(path) if path else Refusal.EXECUTABLE_MISSING
            if reason is None:
                return path
            if problem is Refusal.EXECUTABLE_MISSING:
                problem = reason
        return problem


def _configured_name(environment: Mapping[str, str]) -> PersonalHarness | None:
    return next((name for name in ORDER if VARIABLES[name] in environment), None)


def service_harness(environment: Mapping[str, str]) -> Harness | None:
    if MANAGED in environment and PRIMARY in environment:
        for name, variable in VARIABLES.items():
            if environment[PRIMARY] == name and variable in environment:
                return Harness(name, environment[variable])
        return None
    name = _configured_name(environment) or "codex"
    return Harness(name, environment.get(VARIABLES[name]))


def select_harness(
    environment: Mapping[str, str],
    codex: str | None,
    pi: bool,
    claude: bool = False,
    *,
    default: PersonalHarness | None = None,
) -> Harness | None:
    selected: set[PersonalHarness] = set()
    if codex is not None:
        selected.add("codex")
    if pi:
        selected.add("pi")
    if claude:
        selected.add("claude")
    if len(selected) > 1:
        return None
    if selected:
        name = selected.pop()
        return Harness(
            name, codex if codex is not None else environment.get(VARIABLES[name])
        )
    preferred = default or _configured_name(environment)
    if preferred is not None:
        return Harness(preferred, environment.get(VARIABLES[preferred]), automatic=True)
    path = environment.get("PATH", os.defpath)
    for candidate in ORDER:
        found = shutil.which(candidate, path=path)
        if found and executable_refusal(str(Path(found).absolute())) is None:
            return Harness(candidate, automatic=True)
    for candidate in ORDER:
        if not isinstance(Harness(candidate).discover(environment), Refusal):
            return Harness(candidate, automatic=True)
    return Harness("codex", automatic=True)
