import asyncio
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from kora.ir.coding import CodingProject, CodingRequest, commit_id, project_name
from kora.ir.vcs_ref_json import decode_strict_json
from kora.plugins.harness.coding import CodingWorkspace
from kora.plugins.harness.coding_media import MAX_IMAGE_BYTES, InvalidImage, check_image
from kora.plugins.vcs.git.personal import PersonalRepository, WorktreeError

SKILL_BYTES = 262144


class CodingConfigurationError(Exception):
    pass


def _verify_file(path: Path, blob: bytes) -> None:
    if not blob or path.resolve(strict=True) != path:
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


@dataclass(frozen=True, slots=True, repr=False)
class PersonalCoding:
    repositories: tuple[PersonalRepository, ...] = ()
    search_path: str = ""

    @property
    def projects(self) -> tuple[CodingProject, ...]:
        return tuple(repo.project for repo in self.repositories)

    @classmethod
    def configured(
        cls, value: str | None, search_path: str, home: Path
    ) -> "PersonalCoding":
        if value is None:
            return cls()
        paths = [
            part
            for part in search_path.split(os.pathsep)
            if part.startswith("/") and part.isprintable()
        ]
        mapping = decode_strict_json(value.encode(), 65536, 3)
        if not isinstance(mapping, dict) or not 1 <= len(mapping) <= 32 or not paths:
            raise CodingConfigurationError()
        repositories: list[PersonalRepository] = []
        for repo, entry in mapping.items():
            if (
                not project_name(repo)
                or not isinstance(entry, dict)
                or entry.keys() - {"path", "rev", "mcp"}
                or not isinstance(path := entry.get("path"), str)
                or not path.isprintable()
                or not isinstance(rev := entry.get("rev"), str)
                or not commit_id(rev)
                or not isinstance(mcp := entry.get("mcp", False), bool)
            ):
                raise CodingConfigurationError()
            source = Path(path)
            try:
                canonical = source.resolve(strict=True)
            except (OSError, RuntimeError):
                raise CodingConfigurationError() from None
            if source != canonical or not (source / ".git").exists():
                raise CodingConfigurationError()
            parent = home / "src" / "worktrees" / source.name
            if parent.is_relative_to(source):
                raise CodingConfigurationError()
            repositories.append(
                PersonalRepository(CodingProject(repo, rev, mcp), source, parent)
            )
        return cls(tuple(repositories), os.pathsep.join(paths))

    async def prepare(
        self,
        request: CodingRequest,
        attempt: str,
        *,
        stop: asyncio.Event,
        deadline: float,
    ) -> tuple[PersonalRepository, CodingWorkspace]:
        repo = next(
            (entry for entry in self.repositories if entry.project.permits(request)),
            None,
        )
        if repo is None:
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
        return repo, CodingWorkspace(
            root,
            tuple(root / name for name in request.images),
            tuple(root / name for name in request.skills),
            self.search_path,
            request.mcp,
        )
