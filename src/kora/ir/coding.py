import re
from dataclasses import dataclass

from kora.ir.json import JsonObject, JsonValue, fits_utf8

AGENT_FIELDS = frozenset({"harness", "workspace", "output_schema", "prompt"})
MAX_CODING_TURNS = 128
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")


@dataclass(frozen=True, slots=True)
class CodingProject:
    repo: str
    rev: str
    mcp: bool

    def permits(self, request: "CodingRequest") -> bool:
        return (
            self.repo == request.repo
            and self.rev == request.rev
            and (self.mcp or not request.mcp)
        )


@dataclass(frozen=True, slots=True)
class CodingRequest:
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


def coding_request(config: JsonObject) -> CodingRequest | None:
    if frozenset(config) - {"skills", "coding"} != AGENT_FIELDS or config.get(
        "harness"
    ) not in ("codex", "pi"):
        return None
    return coding_workspace(config)


def coding_workspace(config: JsonObject) -> CodingRequest | None:
    options = config.get("coding")
    workspace = config.get("workspace")
    if (
        not isinstance(options, dict)
        or options.keys() - {"images", "mcp"}
        or not isinstance(workspace, dict)
        or workspace.keys() != {"repo", "rev"}
    ):
        return None
    repo = workspace["repo"]
    rev = workspace["rev"]
    mcp = options.get("mcp", False)
    images = _files(options.get("images", []), 4)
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
    return CodingRequest(repo, rev, mcp, images, skills)
