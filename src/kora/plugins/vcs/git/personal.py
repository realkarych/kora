import asyncio
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from kora.executor.launcher import LaunchSpec, ProcessLauncher
from kora.ir.agent_workspace import RepositoryGrant, commit_id
from kora.plugins.vcs.git.environment import git_environment, trusted_options

GIT = "/usr/bin/git"
MAX_PATCH_BYTES = 8 * 1024 * 1024
ATTEMPT = re.compile(r"[0-7][0-9A-HJKMNP-TV-Z]{25}")


class WorktreeError(Exception):
    pass


def canonical_path(path: Path) -> bool:
    try:
        return path.resolve(strict=True) == path
    except (OSError, RuntimeError):
        return False


def valid_worktree_parent(parent: Path, source: Path) -> bool:
    if (
        not parent.is_absolute()
        or ".." in parent.parts
        or parent.is_relative_to(source)
    ):
        return False
    for directory in (parent, *parent.parents):
        try:
            info = directory.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if not stat.S_ISDIR(info.st_mode):
            return False
        if directory in (parent, parent.parent) and (
            info.st_uid != os.getuid() or info.st_mode & 0o022
        ):
            return False
    return True


async def _git(
    root: Path,
    *arguments: str,
    deadline: float,
    stop: asyncio.Event,
    limit: int = 4096,
    index: Path | None = None,
) -> bytes:
    environment = git_environment(GIT, os.devnull, trusted_options(os.devnull, ()))
    environment["GIT_NO_REPLACE_OBJECTS"] = "1"
    environment["GIT_NO_LAZY_FETCH"] = "1"
    environment["GIT_LITERAL_PATHSPECS"] = "1"
    environment["GIT_CEILING_DIRECTORIES"] = str(root.parent)
    if index is not None:
        environment["GIT_INDEX_FILE"] = str(index)
    remaining = min(60.0, deadline - asyncio.get_running_loop().time())
    if stop.is_set() or remaining <= 0:
        raise WorktreeError()
    spec = LaunchSpec(
        (GIT, *arguments),
        root,
        environment,
        None,
        int(remaining * 1_000_000_000),
        limit,
        4096,
    )
    process = asyncio.create_task(ProcessLauncher().run(spec))
    cancelled = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait((process, cancelled), return_when=asyncio.FIRST_COMPLETED)
        if stop.is_set():
            raise WorktreeError()
        outcome = process.result()
    finally:
        cancelled.cancel()
        process.cancel()
        await asyncio.gather(cancelled, process, return_exceptions=True)
    if not outcome.succeeded or outcome.stdout_overflow or stop.is_set():
        raise WorktreeError()
    return outcome.stdout


@dataclass(frozen=True, slots=True, repr=False)
class PersonalRepository:
    project: RepositoryGrant
    source: Path
    parent: Path

    @classmethod
    async def from_head(
        cls, source: Path, parent: Path, deadline: float
    ) -> "PersonalRepository":
        head = await _git(
            source,
            "rev-parse",
            "--verify",
            "HEAD^{commit}",
            deadline=deadline,
            stop=asyncio.Event(),
        )
        rev = head.decode("ascii").strip()
        if not commit_id(rev):
            raise WorktreeError()
        return cls(RepositoryGrant(source.name, rev, False), source, parent)

    async def checkout(
        self, attempt: str, *, deadline: float, stop: asyncio.Event
    ) -> Path:
        if ATTEMPT.fullmatch(attempt) is None:
            raise WorktreeError()
        revision = self.project.rev
        top = await _git(
            self.source, "rev-parse", "--show-toplevel", deadline=deadline, stop=stop
        )
        commit = await _git(
            self.source,
            "rev-parse",
            "--verify",
            revision + "^{commit}",
            deadline=deadline,
            stop=stop,
        )
        if (
            top != os.fsencode(self.source) + b"\n"
            or commit != revision.encode() + b"\n"
        ):
            raise WorktreeError()
        if not valid_worktree_parent(self.parent, self.source):
            raise WorktreeError()
        self.parent.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.parent.mkdir(mode=0o700, exist_ok=True)
        if not valid_worktree_parent(self.parent, self.source):
            raise WorktreeError()
        worktree = self.parent / ("kora-" + attempt)
        worktree.mkdir(mode=0o700)
        await _git(
            self.source,
            "worktree",
            "add",
            "--quiet",
            "--no-track",
            "-b",
            "kora/" + attempt,
            str(worktree),
            revision,
            deadline=deadline,
            stop=stop,
        )
        head = await _git(worktree, "rev-parse", "HEAD", deadline=deadline, stop=stop)
        if head != commit:
            raise WorktreeError()
        return worktree

    async def blob(
        self, name: str, limit: int, *, deadline: float, stop: asyncio.Event
    ) -> bytes:
        return await _git(
            self.source,
            "cat-file",
            "blob",
            self.project.rev + ":" + name,
            deadline=deadline,
            stop=stop,
            limit=limit,
        )

    async def _check_binding(
        self, worktree: Path, *, deadline: float, stop: asyncio.Event
    ) -> None:
        attempt = worktree.name.removeprefix("kora-")
        if (
            ATTEMPT.fullmatch(attempt) is None
            or worktree != self.parent / ("kora-" + attempt)
            or not valid_worktree_parent(self.parent, self.source)
            or not canonical_path(worktree)
            or (worktree / ".git").is_symlink()
            or not (worktree / ".git").is_file()
        ):
            raise WorktreeError()
        common = await _git(
            self.source,
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
            deadline=deadline,
            stop=stop,
        )
        binding = await _git(
            worktree,
            "rev-parse",
            "--path-format=absolute",
            "--show-toplevel",
            "--git-common-dir",
            "--symbolic-full-name",
            "HEAD",
            deadline=deadline,
            stop=stop,
        )
        expected = os.fsencode(worktree) + b"\n" + common
        if binding != expected + f"refs/heads/kora/{attempt}\n".encode():
            raise WorktreeError()

    async def save_patch(
        self, worktree: Path, *, deadline: float, stop: asyncio.Event
    ) -> bytes:
        await self._check_binding(worktree, deadline=deadline, stop=stop)
        with tempfile.TemporaryDirectory(dir=self.parent) as temporary:
            root = Path(temporary)
            index = root / "index"

            async def run(*args: str) -> bytes:
                return await _git(
                    worktree,
                    *args,
                    deadline=deadline,
                    stop=stop,
                    index=index,
                    limit=MAX_PATCH_BYTES,
                )

            await run("read-tree", "HEAD")
            await run("add", "--intent-to-add", "--", ".")
            patch = await run(
                "diff",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                "--binary",
                "--no-color",
                "--no-textconv",
                "--no-ext-diff",
                self.project.rev,
                "--",
            )
            output = root / "changes.patch"
            output.write_bytes(patch)
            output.chmod(0o600)
            os.link(output, worktree.with_suffix(".patch"))
            return patch
