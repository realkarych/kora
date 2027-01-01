import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import (
    MISSING,
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
)

from kora.ir.config import (
    CommandConfig,
    Effort,
    Feature,
    HarnessModel,
    Temperature,
    Workspace,
)
from kora.ir.json import JsonObject, JsonValue, fits_utf8
from kora.ir.record import require_array
from kora.ir.topology import AgentNode
from kora.ir.vcs_ref_json import canonical_bytes

PersonalHarness = Literal["codex", "pi", "claude"]
PERSONAL_HARNESSES: tuple[PersonalHarness, ...] = ("codex", "pi", "claude")
AGENT_FIELDS = frozenset({"harness", "workspace", "output_schema", "prompt"})


def _features(values: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    if len(set(values)) != len(values):
        raise ValueError("duplicate_disabled_feature")
    return tuple(values)


class HarnessOptions(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    tools: StrictBool | MISSING = MISSING
    disabled_features: (
        Annotated[
            tuple[Feature, ...] | list[Feature],
            BeforeValidator(require_array),
            Field(max_length=32),
            AfterValidator(_features),
        ]
        | MISSING
    ) = MISSING
    model: HarnessModel | MISSING = MISSING
    effort: Effort | MISSING = MISSING
    temperature: Temperature | MISSING = MISSING


DEFAULT_OPTIONS = HarnessOptions()
HARNESS_FIELDS = frozenset(HarnessOptions.model_fields)
MAX_PERSONAL_TURNS = 128
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")


@dataclass(frozen=True, slots=True)
class RepositoryGrant:
    repo: str
    rev: str
    mcp: bool

    refs: tuple[str, ...] = ()
    upstream: str | None = None
    commands: tuple["CommandProfile", ...] = ()
    literals: bool = False
    resolve: Callable[[str], Awaitable[str | None]] | None = field(
        default=None, compare=False, repr=False
    )

    def permits(self, request: "RepositoryRequest") -> bool:
        return (
            self.repo == request.repo
            and (self.rev == request.rev or request.rev in self.refs)
            and (self.mcp or not request.mcp)
        )


@dataclass(frozen=True, slots=True)
class RepositoryRequest:
    repo: str
    rev: str
    mcp: bool
    images: tuple[str, ...]
    skills: tuple[str, ...]
    resolved_rev: str | None = None


def project_name(value: str) -> bool:
    return (
        value != "local"
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", value) is not None
    )


def commit_id(value: str) -> bool:
    return re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", value) is not None


def _files(value: JsonValue, maximum: int) -> tuple[str, ...] | None:
    if not isinstance(value, list) or len(value) > maximum:
        return None
    result: list[str] = []
    for name in value:
        if (
            not isinstance(name, str)
            or name in result
            or not name.isprintable()
            or not fits_utf8(name, 512)
            or "\\" in name
            or any(part.lower() in {"", ".", "..", ".git"} for part in name.split("/"))
        ):
            return None
        result.append(name)
    return tuple(result)


MEDIA_OPTIONS = frozenset({"media_mode", "media_provider"})
LOCAL_FIELDS = MEDIA_OPTIONS | {"images", "skills", "mcp", "required_mcp", "media"}
VIDEO_SUFFIXES = (".mp4", ".mov", ".webm", ".mkv")


def _video_options(config: JsonObject, media: tuple[str, ...]) -> bool:
    if MEDIA_OPTIONS.isdisjoint(config):
        return True
    if (
        len(media) != 1
        or not (
            media[0].startswith("inputs.") or media[0].lower().endswith(VIDEO_SUFFIXES)
        )
        or bool(config.keys() & {"required_mcp", "skills", "images"})
        or config.get("workspace", {"repo": "local"}) != {"repo": "local"}
    ):
        return False
    if config.get("media_mode") == "frames":
        return "media_provider" not in config and config.get("mcp", False) is False
    provider = config.get("media_provider")
    return (
        config.get("media_mode") == "native"
        and config.get("mcp") is True
        and isinstance(provider, str)
        and re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", provider) is not None
    )


def valid_tool_setting(config: JsonObject) -> bool:
    if "tools" not in config:
        return True
    harness = config.get("harness")
    if harness not in ("codex", "pi"):
        return False
    if config["tools"] is not False:
        return config["tools"] is True
    model = config.get("model")
    return (
        config.get("workspace") == {"repo": "local"}
        and not config.get("mcp")
        and not config.get("required_mcp")
        and not config.get("skills")
        and not config.get("media_provider")
        and (not config.get("media") or config.get("media_mode") == "frames")
        and (
            harness == "codex"
            or isinstance(model, str)
            and pi_subscription_model(model)
        )
    )


def pi_subscription_model(model: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", model) is not None


def local_options(config: JsonObject) -> bool:
    images = _files(config.get("images", []), 4)
    skills = _files(config.get("skills", []), 16)
    media = _files(config.get("media", []), 16)
    servers = _files(config.get("required_mcp", []), 16)
    return (
        images is not None
        and all(name.lower().endswith(IMAGE_SUFFIXES) for name in images)
        and skills is not None
        and all(name.endswith("/SKILL.md") for name in skills)
        and media is not None
        and _video_options(config, media)
        and all(
            not name.startswith("inputs.")
            or re.fullmatch(
                r"inputs[.][a-z][a-z0-9_]*(?:[.][A-Za-z_][A-Za-z0-9_]*)*", name
            )
            for name in media
        )
        and servers is not None
        and all(project_name(server) for server in servers)
        and isinstance(config.get("mcp", False), bool)
        and (not servers or config.get("mcp") is True)
    )


def requires_repository(node: AgentNode) -> bool:
    config = node.config
    return (
        config.harness in PERSONAL_HARNESSES
        and not (
            config.harness == "claude"
            and any(output.type == "VcsRef" for output in node.outputs.values())
            and (
                config.trust_repo_config is False
                or not any(
                    output.type == "StructuredOutput"
                    for output in node.outputs.values()
                )
            )
        )
        and config.workspace.repo != "local"
        and config.output_schema is not MISSING
    )


def repository_request(config: JsonObject) -> RepositoryRequest | None:
    if (
        frozenset(config) - HARNESS_FIELDS - LOCAL_FIELDS != AGENT_FIELDS
        or config.get("harness") not in PERSONAL_HARNESSES
    ):
        return None
    return pinned_workspace(config)


def pinned_workspace(config: JsonObject) -> RepositoryRequest | None:
    if not MEDIA_OPTIONS.isdisjoint(config):
        return None
    workspace = config.get("workspace")
    if not isinstance(workspace, dict) or (
        workspace.keys() != {"repo", "rev"}
        and not (
            workspace.keys() == {"repo", "rev", "from_ref"}
            and workspace.get("from_ref") == "inputs.change"
        )
    ):
        return None
    repo = workspace["repo"]
    rev = workspace["rev"]
    mcp = config.get("mcp", False)
    images = _files(config.get("images", []), 4)
    skills = _files(config.get("skills", []), 16)
    if (
        not isinstance(repo, str)
        or not project_name(repo)
        or not isinstance(rev, str)
        or not revision_name(rev)
        or not isinstance(mcp, bool)
        or images is None
        or any(not name.lower().endswith(IMAGE_SUFFIXES) for name in images)
        or skills is None
        or any(name.rsplit("/", 1)[-1] != "SKILL.md" for name in skills)
    ):
        return None
    return RepositoryRequest(repo, rev, mcp, images, skills)


def revision_name(value: str) -> bool:
    if commit_id(value):
        return True
    return (
        bool(value)
        and value.isprintable()
        and not re.fullmatch(r"[0-9a-fA-F]{7,64}", value)
        and fits_utf8(value, 512)
        and not value.startswith(("-", "/"))
        and not value.endswith(("/", "."))
        and value != "@"
        and ".." not in value
        and not re.search(r"[\s~^:?*\[\\{}]", value)
        and all(
            part and not part.startswith(".") and not part.endswith(".lock")
            for part in value.split("/")
        )
        and (
            not value.startswith("refs/")
            or re.fullmatch(r"refs/(heads|remotes/[^/]+)/.+", value) is not None
        )
    )


@dataclass(frozen=True, slots=True, repr=False)
class CommandProfile:
    name: str
    argv: tuple[str, ...]
    max_timeout_seconds: int

    @property
    def digest(self) -> str:
        return sha256(
            canonical_bytes(
                {
                    "argv": list(self.argv),
                    "profile": self.name,
                    "max_timeout_seconds": self.max_timeout_seconds,
                }
            )
        ).hexdigest()


MAX_COMMAND_ARGV = 128


def _checked_argv(value: Sequence[JsonValue]) -> tuple[str, ...]:
    if not 1 <= len(value) <= MAX_COMMAND_ARGV:
        raise ValueError("Invalid command arguments")
    argv: list[str] = []
    for item in value:
        if (
            not isinstance(item, str)
            or not item.isprintable()
            or not fits_utf8(item, 4096)
            or any(
                x in item for x in ("{{", "{%", "{#", "{resource_root}", "{input_root}")
            )
        ):
            raise ValueError("Invalid command argument")
        argv.append(item)
    executable = argv[0]
    if (
        not executable
        or executable.startswith("-")
        or ("/" in executable and not executable.startswith("/"))
        or executable.rsplit("/", 1)[-1].lower()
        in {
            "sh",
            "bash",
            "dash",
            "zsh",
            "ksh",
            "fish",
            "csh",
            "tcsh",
            "ash",
            "pwsh",
            "powershell",
            "cmd",
            "cmd.exe",
            "env",
            "busybox",
        }
    ):
        raise ValueError("Use a direct executable")
    return tuple(argv)


def command_argv(value: JsonValue) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ValueError("Invalid command arguments")
    return _checked_argv(value)


def command_profiles(value: JsonValue) -> tuple[CommandProfile, ...]:
    if not isinstance(value, dict) or len(value) > 64:
        raise ValueError("Invalid command profiles")
    profiles: list[CommandProfile] = []
    for name, profile in value.items():
        if (
            not project_name(name)
            or not isinstance(profile, dict)
            or profile.keys() - {"argv", "max_timeout_seconds"}
        ):
            raise ValueError("Invalid command profile")
        maximum = profile.get("max_timeout_seconds", 90)
        if type(maximum) is not int or not 1 <= maximum <= 1800:
            raise ValueError("Invalid command timeout")
        profiles.append(
            CommandProfile(name, command_argv(profile.get("argv")), maximum)
        )
    return tuple(profiles)


def repository_grant(
    repo: str,
    entry: JsonObject,
    *,
    team: bool,
    profiles: tuple[CommandProfile, ...] = (),
) -> RepositoryGrant:
    rev = entry.get("rev", "")
    refs = entry.get("refs", [])
    mcp = entry.get("mcp", False)
    if (
        not project_name(repo)
        or entry.keys() - {"path", "mcp", "rev", "refs", "upstream", "commands"}
        or not isinstance(mcp, bool)
        or not isinstance(rev, str)
        or "rev" in entry
        and not commit_id(rev)
        or not isinstance(refs, list)
        or len(refs) > 64
        or not (refs or rev)
    ):
        raise ValueError("Invalid repository grant")
    allowed: list[str] = []
    for ref in refs:
        if (
            not isinstance(ref, str)
            or not revision_name(ref)
            or commit_id(ref)
            or ref in allowed
        ):
            raise ValueError("Invalid repository ref")
        allowed.append(ref)
    upstream = entry.get("upstream")
    remote = None
    if "upstream" in entry:
        if upstream is True:
            remote = "origin"
        elif (
            isinstance(upstream, dict)
            and upstream.keys() == {"remote"}
            and isinstance(key := upstream["remote"], str)
            and project_name(key)
            and revision_name(key)
        ):
            remote = key
        else:
            raise ValueError("Invalid upstream")
        if not refs:
            raise ValueError("Upstream requires explicit refs")
    commands = entry.get("commands", {})
    if commands is True and not team:
        literals = True
    else:
        literals = False
        profiles += command_profiles(commands)
    if len({p.name for p in profiles}) != len(profiles):
        raise ValueError("Duplicate command")
    return RepositoryGrant(repo, rev, mcp, tuple(allowed), remote, profiles, literals)


def trusted_command(config: JsonObject) -> bool:
    return (
        "cmd" in config
        and pinned_workspace(config) is not None
        and "timeout_seconds" in config
    )


_TRUSTED_COMMAND_FIELDS = frozenset(
    {"cmd", "workspace", "timeout_seconds", "output_file", "extensions"}
)


def is_pinned_command_workspace(workspace: Workspace) -> bool:
    return (
        not workspace.extensions
        and workspace.rev is not MISSING
        and project_name(workspace.repo)
        and revision_name(workspace.rev)
        and (workspace.from_ref is MISSING or workspace.from_ref == "inputs.change")
    )


def trusted_command_report_schema(
    output_schema: JsonObject | None = None,
) -> JsonObject:
    properties: JsonObject = {
        key: {"type": kind}
        for key, kind in (
            ("passed", "boolean"),
            ("exit_code", "integer"),
            ("duration_ms", "integer"),
            ("timed_out", "boolean"),
            ("repo", "string"),
            ("base_commit", "string"),
            ("command_digest", "string"),
            ("stdout_tail", "string"),
            ("stderr_tail", "string"),
        )
    }
    for key in ("change_commit", "patch_sha256"):
        properties[key] = {"type": ["string", "null"]}
    if output_schema is not None:
        properties["output"] = output_schema
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


TRUSTED_COMMAND_REPORT_SCHEMA: JsonObject = trusted_command_report_schema()


def trusted_command_issue(config: CommandConfig) -> str | None:
    if (
        config.timeout_seconds is MISSING
        or not is_pinned_command_workspace(config.workspace)
        or config.extensions
        or any(
            getattr(config, field) is not MISSING
            for field in type(config).model_fields
            if field not in _TRUSTED_COMMAND_FIELDS
        )
        or (config.output_file is not MISSING and not project_name(config.output_file))
    ):
        return "Use a registered workspace and a simple output filename."
    if config.cmd[0] == "kora-profile":
        if len(config.cmd) != 2 or not project_name(config.cmd[1]):
            return "Use one named command profile."
        return None
    try:
        _checked_argv(config.cmd)
    except ValueError:
        return "Use static arguments and a direct executable."
    return None


def authorize_command(
    config: JsonObject, projects: tuple[RepositoryGrant, ...], *, team: bool
) -> CommandProfile:
    request = pinned_workspace(config)
    timeout = config.get("timeout_seconds")
    cmd = config.get("cmd")
    output = config.get("output_file")
    if (
        request is None
        or config.keys() - {"workspace", "cmd", "timeout_seconds", "output_file"}
        or type(timeout) is not int
        or not 1 <= timeout <= 1800
        or not isinstance(cmd, list)
        or not cmd
        or output is not None
        and (not isinstance(output, str) or not project_name(output))
    ):
        raise ValueError("Invalid trusted command")
    for project in projects:
        if not project.permits(request):
            continue
        if cmd[0] == "kora-profile":
            for profile in project.commands:
                if (
                    cmd == ["kora-profile", profile.name]
                    and timeout <= profile.max_timeout_seconds
                ):
                    return profile
        elif project.literals and not team:
            return CommandProfile("", command_argv(cmd), 1800)
    raise ValueError("Command not authorized")
