import asyncio
import json
import os
import stat
from dataclasses import dataclass, replace
from pathlib import Path

from kora.client.personal import PersonalStartupRefusal as Refusal
from kora.ir.agent_workspace import (
    VIDEO_SUFFIXES,
    RepositoryGrant,
    RepositoryRequest,
    command_profiles,
    local_options,
    project_name,
    repository_grant,
)
from kora.ir.json import JsonObject, JsonValue
from kora.ir.transforms import project
from kora.ir.vcs_ref import VcsRef
from kora.ir.vcs_ref_json import JsonRefusal, decode_strict_json
from kora.plugins.harness.coding_media import MAX_IMAGE_BYTES, InvalidImage, check_image
from kora.plugins.harness.coding_media import SKILL_BYTES as SKILL_BYTES
from kora.plugins.harness.media_staging import MEDIA_TYPES, stage_media
from kora.plugins.harness.video import VideoInput, extract_frames
from kora.plugins.harness.workspace import AgentWorkspace
from kora.plugins.vcs.git.personal import (
    PersonalRepository,
    WorktreeError,
    canonical_path,
    valid_worktree_parent,
)


class RepositoryConfigurationError(Exception):
    def __init__(self, reason: Refusal = Refusal.CODING_CONFIGURATION) -> None:
        super().__init__()
        self.reason = reason


def _worktree_parent(root: Path, source: Path) -> Path:
    if not (source / ".git").exists():
        raise RepositoryConfigurationError(Refusal.REPOSITORY_PATH)
    parent = root / source.name
    if not valid_worktree_parent(parent, source):
        raise RepositoryConfigurationError(Refusal.WORKTREES_DIRECTORY)
    return parent


async def _from_paths(
    value: str, home: Path, worktrees: Path
) -> tuple[PersonalRepository, ...]:
    parts = value.replace(",", os.pathsep).split(os.pathsep)
    if len(value.encode()) > 65536 or len(parts) > 32:
        raise RepositoryConfigurationError()
    repositories: dict[str, PersonalRepository] = {}
    deadline = asyncio.get_running_loop().time() + 10
    for part in parts:
        path = part.strip()
        if not path or not path.isprintable():
            raise RepositoryConfigurationError(Refusal.REPOSITORY_PATH)
        source = (home / path[2:] if path.startswith("~/") else Path(path)).resolve(
            strict=True
        )
        if not project_name(source.name) or source.name in repositories:
            raise RepositoryConfigurationError(Refusal.REPOSITORY_NAME)
        parent = _worktree_parent(worktrees, source)
        repositories[source.name] = await PersonalRepository.from_head(
            source, parent, deadline
        )
    return tuple(repositories.values())


def _verify_file(path: Path, blob: bytes) -> None:
    if not blob or not canonical_path(path):
        raise WorktreeError()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as reader:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_size != len(blob)
            or reader.read(len(blob) + 1) != blob
        ):
            raise WorktreeError()


def _names(value: JsonValue) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
        raise WorktreeError()
    return tuple(str(name) for name in value)


def local_file(root: Path | None, name: JsonValue) -> Path:
    if (
        root is None
        or not root.is_absolute()
        or not isinstance(name, str)
        or not name.isprintable()
        or len(name) > 512
        or "\\" in name
        or any(part.lower() in {"", ".", "..", ".git"} for part in name.split("/"))
    ):
        raise WorktreeError()
    source = root.resolve(strict=True) / name
    if source.resolve(strict=True) != source or not source.is_file():
        raise WorktreeError()
    return source


@dataclass(frozen=True, slots=True, repr=False)
class PersonalRepositories:
    repositories: tuple[PersonalRepository, ...] = ()
    search_path: str = os.defpath

    media_root: Path | None = None
    skills_root: Path | None = None

    def discover(self, directories: JsonValue, extensions: list[str]) -> JsonObject:
        if (
            self.media_root is None
            or not self.media_root.is_absolute()
            or not isinstance(directories, list)
            or len(directories) > 32
            or not set(extensions) <= MEDIA_TYPES.keys()
        ):
            raise WorktreeError()
        root = self.media_root.resolve(strict=True)
        found: dict[str, JsonValue] = {}
        remaining = 4096
        for channel in directories:
            if (
                not isinstance(channel, str)
                or not project_name(channel)
                or channel.startswith(".")
            ):
                raise WorktreeError()
            directory = root / channel
            if directory.resolve(strict=True) != directory:
                raise WorktreeError()
            for file in directory.iterdir():
                remaining -= 1
                if remaining < 0:
                    raise WorktreeError()
                if file.name.startswith(".") or file.suffix.lower() not in extensions:
                    continue
                if not file.is_file() or file.is_symlink():
                    continue
                key = file.relative_to(root).as_posix()
                if len(key) > 256 or len(found) >= 512:
                    raise WorktreeError()
                local_file(root, key)
                found[key] = {"id": key, "file": key, "channel": channel}
        return {"items": [found[key] for key in sorted(found)]}

    def local_skills(self, names: tuple[str, ...]) -> tuple[Path, ...]:
        remaining = SKILL_BYTES
        paths: list[Path] = []
        for name in names:
            path = local_file(self.skills_root, name)
            with path.open("rb") as source:
                data = source.read(remaining + 1)
            remaining -= len(data)
            if remaining < 0 or not data.decode().strip() or b"\0" in data:
                raise WorktreeError()
            paths.append(path)
        return tuple(paths)

    def attachments(
        self,
        config: JsonObject,
        inputs: JsonObject,
        workspace: AgentWorkspace | None,
        root: Path,
        *,
        prompt: str = "",
    ) -> AgentWorkspace:
        if workspace is None:
            workspace = AgentWorkspace.scratch(
                root / "workspace",
                self.search_path,
                mcp=config.get("mcp") is True,
                skills=self.local_skills(_names(config.get("skills", []))),
            )
            if workspace.skills and self.skills_root is not None:
                workspace = replace(
                    workspace, skills_root=self.skills_root.resolve(strict=True)
                )
            images = tuple(
                local_file(self.media_root, name)
                for name in _names(config.get("images", []))
            )
            if images:
                image_dir = root / "images"
                image_dir.mkdir(mode=0o700)
                workspace = replace(
                    workspace,
                    images_root=image_dir.resolve(strict=True),
                    images=stage_media(
                        images, image_dir, max_total_bytes=MAX_IMAGE_BYTES
                    ),
                )
        sources = tuple(
            local_file(
                self.media_root,
                project(inputs, name[7:]) if name.startswith("inputs.") else name,
            )
            for name in _names(config.get("media", []))
        )
        if "media_mode" in config:
            if (
                not local_options(config)
                or len(sources) != 1
                or sources[0].suffix.lower() not in VIDEO_SUFFIXES
                or str(sources[0]) in prompt
                or json.dumps(str(sources[0]), ensure_ascii=False)[1:-1] in prompt
            ):
                raise WorktreeError()
            mode = config["media_mode"]
            if mode not in ("frames", "native"):
                raise WorktreeError()
            provider = config.get("media_provider")
            (source,) = stage_media(sources, root)
            return replace(
                workspace,
                video=VideoInput(
                    mode, provider if isinstance(provider, str) else None, source
                ),
            )
        return replace(
            workspace,
            media=stage_media(sources, root),
            mcp_servers=_names(config.get("required_mcp", [])),
        )

    async def prepare_frames(
        self, workspace: AgentWorkspace, *, deadline: float, stop: asyncio.Event
    ) -> AgentWorkspace:
        video = workspace.video
        if video is None or video.mode != "frames" or video.source is None:
            raise WorktreeError()
        source = video.source
        frames = await extract_frames(
            source, self.search_path, deadline=deadline, stop=stop
        )
        source.unlink()
        video.source = None
        images = video.prepare(frames, source.parent)
        return replace(workspace, images_root=source.parent, images=images)

    @property
    def projects(self) -> tuple[RepositoryGrant, ...]:
        return tuple(
            replace(repo.project, resolve=repo.resolve) for repo in self.repositories
        )

    @classmethod
    def configured(
        cls,
        value: str | None,
        search_path: str,
        home: Path,
        *,
        team: bool = False,
        state: Path | None = None,
        commands: str | None = None,
        worktrees: Path | None = None,
    ) -> "PersonalRepositories":
        paths = [
            part
            for part in search_path.split(os.pathsep)
            if part.startswith("/") and part.isprintable()
        ]
        try:
            raw = decode_strict_json(
                (commands if commands is not None else "{}").encode(), 65536, 6
            )
            if isinstance(raw, JsonRefusal):
                raise ValueError()
            profiles = command_profiles(raw)
        except ValueError:
            raise RepositoryConfigurationError() from None
        if value is None:
            return cls(search_path=os.pathsep.join(paths) or os.defpath)
        root = (
            home / "src/worktrees"
            if team
            else worktrees or home.resolve() / ".local/share/kora/personal/worktrees"
        )
        if not team and paths and not value.lstrip().startswith("{"):
            try:
                return cls(
                    tuple(
                        replace(repo, project=replace(repo.project, commands=profiles))
                        for repo in asyncio.run(_from_paths(value, home, root))
                    ),
                    os.pathsep.join(paths),
                )
            except (OSError, UnicodeError, WorktreeError, RuntimeError):
                raise RepositoryConfigurationError(Refusal.REPOSITORY_PATH) from None
        mapping = decode_strict_json(value.encode(), 65536, 7)
        if not isinstance(mapping, dict) or not 1 <= len(mapping) <= 32 or not paths:
            raise RepositoryConfigurationError()
        repositories: list[PersonalRepository] = []
        for repo, entry in mapping.items():
            if not project_name(repo):
                raise RepositoryConfigurationError(Refusal.REPOSITORY_NAME)
            if not isinstance(entry, dict):
                raise RepositoryConfigurationError()
            try:
                grant = repository_grant(repo, entry, team=team, profiles=profiles)
            except ValueError:
                raise RepositoryConfigurationError() from None
            if not isinstance(path := entry.get("path"), str) or not path.isprintable():
                raise RepositoryConfigurationError(Refusal.REPOSITORY_PATH)
            source = Path(path)
            if not canonical_path(source):
                raise RepositoryConfigurationError(Refusal.REPOSITORY_PATH)
            parent = _worktree_parent(root, source)
            repositories.append(
                PersonalRepository(
                    grant,
                    source,
                    parent,
                    (state or root.parent) / "mirrors" / (repo + ".git")
                    if grant.upstream
                    else None,
                )
            )
        return cls(tuple(repositories), os.pathsep.join(paths))

    async def prune(
        self,
        repo: str,
        requested_ref: str,
        resolved_rev: str,
        attempt: str,
        patch_sha256: str | None,
        dry_run: bool,
    ) -> bool:
        for item in self.repositories:
            if item.project.repo == repo:
                try:
                    pinned = item.pinned(requested_ref, resolved_rev)
                    return await pinned.prune(attempt, patch_sha256, dry_run=dry_run)
                except (WorktreeError, OSError, UnicodeError):
                    return False
        return False

    async def prepare(
        self,
        request: RepositoryRequest,
        attempt: str,
        *,
        stop: asyncio.Event,
        change: VcsRef | None = None,
        patch_sha256: str | None = None,
        deadline: float,
    ) -> tuple[PersonalRepository, AgentWorkspace]:
        repo = next(
            (entry for entry in self.repositories if entry.project.permits(request)),
            None,
        )
        if repo is None:
            raise WorktreeError()
        repo = repo.pinned(request.rev, request.resolved_rev or request.rev)
        base = repo
        if change is not None:
            if patch_sha256 is None:
                raise WorktreeError()
            repo = await repo.verify_change(
                change, patch_sha256, deadline=deadline, stop=stop
            )
        elif patch_sha256 is not None:
            raise WorktreeError()
        files: dict[str, bytes] = {}
        remaining = MAX_IMAGE_BYTES
        for name in request.images:
            blob = await repo.blob(name, remaining, deadline=deadline, stop=stop)
            try:
                check_image(name, blob)
            except InvalidImage:
                raise WorktreeError() from None
            files[name] = blob
            remaining -= len(blob)
        remaining = SKILL_BYTES
        for name in request.skills:
            blob = await repo.blob(name, remaining, deadline=deadline, stop=stop)
            try:
                if not blob.decode().strip() or b"\0" in blob:
                    raise WorktreeError()
            except UnicodeDecodeError:
                raise WorktreeError() from None
            files[name] = blob
            remaining -= len(blob)
        root = await repo.checkout(attempt, deadline=deadline, stop=stop)
        for name, blob in files.items():
            _verify_file(root / name, blob)
        return base, AgentWorkspace(
            root,
            tuple(root / name for name in request.images),
            tuple(root / name for name in request.skills),
            self.search_path,
            request.mcp,
        )
