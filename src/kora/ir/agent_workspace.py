import re
from dataclasses import dataclass
from typing import Literal

from pydantic import MISSING, BaseModel, ConfigDict

from kora.ir.config import Effort, HarnessModel, Temperature
from kora.ir.json import JsonObject, JsonValue, fits_utf8
from kora.ir.topology import AgentNode

PersonalHarness = Literal["codex", "pi", "claude"]
PERSONAL_HARNESSES: tuple[PersonalHarness, ...] = ("codex", "pi", "claude")
AGENT_FIELDS = frozenset({"harness", "workspace", "output_schema", "prompt"})


class HarnessOptions(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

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

    def permits(self, request: "RepositoryRequest") -> bool:
        return (
            self.repo == request.repo
            and self.rev == request.rev
            and (self.mcp or not request.mcp)
        )


@dataclass(frozen=True, slots=True)
class RepositoryRequest:
    repo: str
    rev: str
    mcp: bool
    images: tuple[str, ...]
    skills: tuple[str, ...]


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


def requires_repository(node: AgentNode) -> bool:
    config = node.config
    return (
        config.images is not MISSING
        or config.mcp is not MISSING
        or (
            config.harness in PERSONAL_HARNESSES
            and not (
                config.harness == "claude"
                and any(output.type == "VcsRef" for output in node.outputs.values())
            )
            and config.workspace.repo != "local"
            and config.output_schema is not MISSING
        )
    )


def repository_request(config: JsonObject) -> RepositoryRequest | None:
    if (
        frozenset(config) - HARNESS_FIELDS - {"skills", "images", "mcp"} != AGENT_FIELDS
        or config.get("harness") not in PERSONAL_HARNESSES
    ):
        return None
    return pinned_workspace(config)


def pinned_workspace(config: JsonObject) -> RepositoryRequest | None:
    workspace = config.get("workspace")
    if not isinstance(workspace, dict) or workspace.keys() != {"repo", "rev"}:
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
        or not commit_id(rev)
        or not isinstance(mcp, bool)
        or images is None
        or any(not name.lower().endswith(IMAGE_SUFFIXES) for name in images)
        or skills is None
        or any(name.rsplit("/", 1)[-1] != "SKILL.md" for name in skills)
    ):
        return None
    return RepositoryRequest(repo, rev, mcp, images, skills)
