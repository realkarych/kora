import asyncio
import os
import re
import tempfile
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from subprocess import TimeoutExpired

from kora.executor.launcher import Ending, LaunchSpec, ProcessLauncher, StepLauncher
from kora.ir.vcs_ref import VcsRef
from kora.plugins.vcs.git.environment import git_environment, trusted_options
from kora.plugins.vcs.git.plans import is_object_id
from kora.plugins.vcs.git.remotes import ReviewRepository, check_bare
from kora.plugins.vcs.git.tools import ToolRefused, resolve_git_tools
from kora.plugins.vcs.local import RemotePin, RemoteRefused, limited_argv
from kora.protocols.deadlines import NANOSECONDS_PER_SECOND
from kora.protocols.vcs import path_fits

MAX_FILE_BYTES = 64 * 1024
MAX_DIFF_BYTES = 128 * 1024
_ULID = r"[0-7][0-9A-HJKMNP-TV-Z]{25}"


class LocalCandidateError(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class CandidateOriginal:
    repo: str
    base_commit: str
    path: str
    blob_sha: str
    content: bytes = field(repr=False)
    pin: RemotePin

    @property
    def sha256(self) -> str:
        return sha256(self.content).hexdigest()


@dataclass(frozen=True, slots=True)
class LocalCandidate:
    ref: VcsRef
    diff: bytes = field(repr=False)
    original_sha256: str
    replacement_sha256: str

    @property
    def diff_sha256(self) -> str:
        return sha256(self.diff).hexdigest()


def _valid_name(name: str) -> bool:
    return (
        type(name) is str
        and len(name) <= 255
        and all(
            re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", part)
            for part in name.split("/")
        )
    )


def _valid_path(path: str) -> bool:
    return (
        type(path) is str
        and path.isascii()
        and path_fits(path)
        and all(
            re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", part)
            and not part.endswith(".")
            for part in path.split("/")
        )
    )


def validate_candidate_target(repo: str, base_commit: str, path: str) -> None:
    if (
        not _valid_name(repo)
        or not _valid_path(path)
        or type(base_commit) is not str
        or not is_object_id(base_commit)
        or not base_commit.strip("0")
    ):
        raise LocalCandidateError("invalid_configuration")


def _require_text(data: bytes) -> None:
    if type(data) is not bytes or len(data) > MAX_FILE_BYTES:
        raise LocalCandidateError("invalid_text")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise LocalCandidateError("invalid_text") from None
    if any(c not in "\r\n\t" and not c.isprintable() for c in text):
        raise LocalCandidateError("invalid_text")


class LocalCandidateRepository:
    """Write a single verified replacement to an administrator-owned bare copy."""

    def __init__(
        self,
        *,
        repo: str,
        directory: Path,
        base_commit: str,
        path: str,
        search_path: Sequence[str],
    ) -> None:
        validate_candidate_target(repo, base_commit, path)
        self.repo = repo
        self.base_commit = base_commit
        self.path = path
        self.launcher: StepLauncher = ProcessLauncher()
        try:
            self.remote = ReviewRepository(str(directory))
            with tempfile.TemporaryDirectory(prefix="kora-candidate-") as temp:
                home = Path(temp).resolve(strict=True)
                self.tools = resolve_git_tools(search_path, home)
                check_bare(self.remote.path, self.tools.git, home)
        except (OSError, RemoteRefused, ToolRefused, TimeoutExpired):
            raise LocalCandidateError("invalid_repository") from None

    async def read_original(self) -> CandidateOriginal:
        """Read the configured Git blob without creating a checkout or a ref."""
        async with self._session() as git:
            return await git.read_original()

    async def read_verified(
        self, branch: str, commit: str, diff_sha256: str, replacement_sha256: str
    ) -> bytes:
        """Read the pinned replacement for the SHA-1 publisher contract."""
        if (
            type(branch) is not str
            or re.fullmatch(f"kora/review/{_ULID}", branch) is None
            or type(commit) is not str
            or len(self.base_commit) != 40
            or re.fullmatch(r"[0-9a-f]{40}", commit) is None
            or not commit.strip("0")
            or any(
                type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None
                for value in (diff_sha256, replacement_sha256)
            )
        ):
            raise LocalCandidateError("invalid_candidate")
        name = "refs/heads/" + branch
        expected = f"{commit} {name} \n".encode()
        async with self._session() as git:
            if await git.head(name) != expected:
                raise LocalCandidateError("candidate_moved")
            await git.require_candidate_commit(commit)
            original = await git.read_original()
            blob, replacement = await git.read_file(commit)
            diff, _ = await git.checked_diff(original, commit, blob)
            if (
                sha256(diff).hexdigest() != diff_sha256
                or sha256(replacement).hexdigest() != replacement_sha256
            ):
                raise LocalCandidateError("candidate_changed")
            if await git.head(name) != expected:
                raise LocalCandidateError("candidate_moved")
            return replacement

    async def commit_verified(
        self,
        run_id: str,
        original: CandidateOriginal,
        replacement: bytes,
        *,
        allow_diff: Callable[[str], bool] | None = None,
        stage_only: bool = False,
    ) -> LocalCandidate:
        """Create the review ref only after any caller check of the full diff."""
        if type(run_id) is not str or re.fullmatch(f"(?:run_)?{_ULID}", run_id) is None:
            raise LocalCandidateError("invalid_run_id")
        _require_text(replacement)
        if (
            type(original) is not CandidateOriginal
            or type(original.content) is not bytes
        ):
            raise LocalCandidateError("original_changed")
        async with self._session() as git:
            current = await git.read_original()
            if current != original:
                raise LocalCandidateError("original_changed")
            if current.content == replacement:
                raise LocalCandidateError("unchanged")
            candidate = await git.prepare_candidate(
                run_id.removeprefix("run_"), current, replacement
            )
            if (
                allow_diff is not None
                and allow_diff(candidate.diff.decode()) is not True
            ):
                raise LocalCandidateError("invalid_diff")
            if not stage_only:
                await git.create_ref(candidate.ref)
            return candidate

    async def attach(self, candidate: LocalCandidate) -> None:
        """Make a staged local commit reachable after recording its review."""
        ref = candidate.ref
        if (
            ref.repo != self.repo
            or ref.base_commit != self.base_commit
            or ref.changed_paths != (self.path,)
            or re.fullmatch(f"kora/review/{_ULID}", ref.branch) is None
        ):
            raise LocalCandidateError("invalid_candidate")
        async with self._session() as git:
            await git.require_candidate_commit(ref.commit)
            original = await git.read_original()
            blob, replacement = await git.read_file(ref.commit)
            diff, _ = await git.checked_diff(original, ref.commit, blob)
            if (
                diff != candidate.diff
                or original.sha256 != candidate.original_sha256
                or sha256(replacement).hexdigest() != candidate.replacement_sha256
            ):
                raise LocalCandidateError("candidate_changed")
            await git.create_ref(ref)

    @asynccontextmanager
    async def _session(self) -> AsyncGenerator["_Git"]:
        try:
            with tempfile.TemporaryDirectory(prefix="kora-candidate-") as temp:
                async with asyncio.timeout(30):
                    git = _Git(self, Path(temp).resolve(strict=True))
                    await git.prepare()
                    yield git
        except (OSError, RemoteRefused):
            raise LocalCandidateError("git_unavailable") from None


class _Git:
    def __init__(self, repository: LocalCandidateRepository, home: Path) -> None:
        self.repository = repository
        self.home = home
        self.root = Path(repository.remote.path)
        if os.pathsep in str(home.parent) or home.is_relative_to(self.root):
            raise LocalCandidateError("invalid_directory")
        self.base = repository.base_commit
        self.scratch = home / "private.git"
        options = (
            *trusted_options(str(home / "hooks"), ()),
            ("core.logAllRefUpdates", "false"),
            ("core.protectHFS", "true"),
            ("core.protectNTFS", "true"),
            ("commit.gpgSign", "false"),
        )
        self.env = git_environment(repository.tools.git, str(home), options)
        self.env.update(
            GIT_CEILING_DIRECTORIES=str(home.parent),
            GIT_NO_REPLACE_OBJECTS="1",
            GIT_NO_LAZY_FETCH="1",
            GIT_LITERAL_PATHSPECS="1",
            GIT_ALLOW_PROTOCOL="",
            GIT_AUTHOR_NAME="Kora",
            GIT_AUTHOR_EMAIL="kora@example.invalid",
            GIT_AUTHOR_DATE="@946684800 +0000",
            GIT_COMMITTER_NAME="Kora",
            GIT_COMMITTER_EMAIL="kora@example.invalid",
            GIT_COMMITTER_DATE="@946684800 +0000",
        )

    def require_same(self) -> None:
        if ReviewRepository(str(self.root)).pin != self.repository.remote.pin:
            raise LocalCandidateError("repository_changed")

    async def run(
        self,
        *args: str,
        stdin: bytes | None = None,
        limit: int = 8192,
        destination: bool = False,
        expected: int = 0,
    ) -> bytes:
        self.require_same()
        tools = self.repository.tools
        directory = self.root if destination else self.scratch
        command = (f"--git-dir={directory}", *args)
        argv = limited_argv(tools.prlimit, tools.git, tools.git, command)
        if tools.prlimit:
            argv = (tools.prlimit, *argv[1:])
        env = self.env.copy()
        if not destination and args[0] != "init":
            env["GIT_OBJECT_DIRECTORY"] = str(self.root / "objects")
        outcome = await self.repository.launcher.run(
            LaunchSpec(
                argv, self.home, env, stdin, 10 * NANOSECONDS_PER_SECOND, limit, 4096
            )
        )
        self.require_same()
        if outcome.stdout_overflow:
            raise LocalCandidateError("output_limit")
        if (
            outcome.ending != Ending.EXITED
            or outcome.exit_code != expected
            or outcome.stderr_dropped
            or outcome.stderr
        ):
            raise LocalCandidateError("git_failed")
        return outcome.stdout

    async def prepare(self) -> None:
        objects = self.root / "objects"
        if (
            any(
                (self.root / name).is_symlink()
                for name in ("packed-refs", "logs", "objects/info", "objects/pack")
            )
            or any(
                os.path.lexists(self.root / name)
                for name in ("objects/info/alternates", "worktrees")
            )
            or any((objects / f"{i:02x}").is_symlink() for i in range(256))
        ):
            raise LocalCandidateError("unsafe_repository")
        fmt = "sha1" if len(self.base) == 40 else "sha256"
        info = await self.run(
            "rev-parse",
            "--is-bare-repository",
            "--show-object-format",
            destination=True,
        )
        if info != f"true\n{fmt}\n".encode():
            raise LocalCandidateError("invalid_repository")
        await self.run("init", "-q", "--bare", "--template=", f"--object-format={fmt}")

    def oid(self, output: bytes) -> str:
        value = output.decode("ascii", "replace").removesuffix("\n")
        if (
            len(value) != len(self.base)
            or not is_object_id(value)
            or not value.strip("0")
        ):
            raise LocalCandidateError("invalid_object")
        return value

    async def require_candidate_commit(self, commit: str) -> None:
        content = await self.run("cat-file", "commit", commit)
        actual = await self.run("hash-object", "-t", "commit", "--stdin", stdin=content)
        if self.oid(actual) != commit:
            raise LocalCandidateError("invalid_object")
        parents = await self.run("rev-list", "--parents", "-1", commit)
        if parents != f"{commit} {self.base}\n".encode():
            raise LocalCandidateError("invalid_parent")

    async def read_original(self) -> CandidateOriginal:
        if await self.run("cat-file", "-t", self.base) != b"commit\n":
            raise LocalCandidateError("invalid_base")
        blob, content = await self.read_file(self.base)
        return CandidateOriginal(
            self.repository.repo,
            self.base,
            self.repository.path,
            blob,
            content,
            self.repository.remote.pin,
        )

    async def read_file(self, commit: str) -> tuple[str, bytes]:
        path = self.repository.path
        entry = await self.run("ls-tree", "-z", commit, "--", path)
        header, _, name = entry.partition(b"\t")
        if name != path.encode() + b"\0" or not header.startswith(b"100644 blob "):
            raise LocalCandidateError("invalid_file")
        blob = self.oid(header.removeprefix(b"100644 blob "))
        size = await self.run("cat-file", "-s", blob)
        if (
            not size.rstrip(b"\n").isdigit()
            or len(size) > 20
            or int(size) > MAX_FILE_BYTES
        ):
            raise LocalCandidateError("invalid_file")
        content = await self.run("cat-file", "blob", blob, limit=MAX_FILE_BYTES)
        _require_text(content)
        actual = await self.run("hash-object", "--no-filters", "--stdin", stdin=content)
        if self.oid(actual) != blob:
            raise LocalCandidateError("invalid_file")
        return blob, content

    async def prepare_candidate(
        self, run_id: str, original: CandidateOriginal, replacement: bytes
    ) -> LocalCandidate:
        branch = f"kora/review/{run_id}"
        await self.run("read-tree", self.base)
        blob = self.oid(
            await self.run(
                "hash-object", "-w", "--no-filters", "--stdin", stdin=replacement
            )
        )
        await self.run("update-index", "--cacheinfo", "100644", blob, original.path)
        tree = self.oid(await self.run("write-tree"))
        commit = self.oid(
            await self.run(
                "commit-tree",
                tree,
                "-p",
                self.base,
                "-m",
                f"Kora review {original.repo} {run_id}",
            )
        )
        diff, stat = await self.checked_diff(original, commit, blob)
        stored = await self.run("cat-file", "blob", blob, limit=MAX_FILE_BYTES)
        if stored != replacement:
            raise LocalCandidateError("unexpected_change")
        ref = VcsRef.model_validate(
            {
                "repo": original.repo,
                "branch": branch,
                "commit": commit,
                "base_commit": self.base,
                "changed_paths": [original.path],
                "diff_stat": stat.decode("ascii").strip(),
                "pushed_by": {
                    "provider_instance": "kora-local",
                    "stable_id": "kora-local-candidate",
                    "kind": "local_service",
                    "display_name": "Kora local candidate",
                },
            }
        )
        return LocalCandidate(
            ref, diff, original.sha256, sha256(replacement).hexdigest()
        )

    async def checked_diff(
        self, original: CandidateOriginal, commit: str, blob: str
    ) -> tuple[bytes, bytes]:
        flags = (
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--text",
            self.base,
            commit,
            "--",
        )
        raw = await self.run("diff", "--raw", "--no-abbrev", "-z", *flags)
        expected = f":100644 100644 {original.blob_sha} {blob} M\0{original.path}\0"
        if raw != expected.encode():
            raise LocalCandidateError("unexpected_change")
        diff = await self.run("diff", "--full-index", *flags, limit=MAX_DIFF_BYTES)
        stat = await self.run("diff", "--shortstat", *flags)
        if not diff or not stat:
            raise LocalCandidateError("invalid_diff")
        return diff, stat

    async def head(self, name: str) -> bytes:
        if any(
            (root / parent).is_symlink()
            for root in (self.root, self.root / "logs")
            for parent in (Path(name), *Path(name).parents)
        ):
            raise LocalCandidateError("unsafe_ref")
        await self.run(
            "symbolic-ref",
            "--quiet",
            "--no-recurse",
            name,
            destination=True,
            expected=1,
        )
        return await self.run(
            "for-each-ref",
            "--format=%(objectname) %(refname) %(symref)",
            name,
            destination=True,
        )

    async def create_ref(self, ref: VcsRef) -> None:
        name = "refs/heads/" + ref.branch
        expected = f"{ref.commit} {name} \n".encode()
        head = await self.head(name)
        if not head:
            try:
                await self.run(
                    "update-ref",
                    "--no-deref",
                    name,
                    ref.commit,
                    "0" * len(self.base),
                    destination=True,
                )
            except LocalCandidateError as error:
                if error.reason != "git_failed":
                    raise
                head = await self.head(name)
                if not head:
                    raise
            else:
                head = await self.head(name)
        if head != expected:
            raise LocalCandidateError("candidate_moved")
