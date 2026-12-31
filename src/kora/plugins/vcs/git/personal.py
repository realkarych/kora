import asyncio
import os
import re
import shutil
import stat
import tempfile
from base64 import b64encode
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from kora.executor.launcher import LaunchSpec, ProcessLauncher
from kora.ir.agent_workspace import RepositoryGrant, commit_id, revision_name
from kora.ir.json import JsonObject, JsonValue
from kora.ir.vcs_ref import VcsRef, VcsRefValidationError, parse_vcs_ref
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
    network: bool = False,
) -> bytes:
    environment = git_environment(GIT, os.devnull, trusted_options(os.devnull, ()))
    environment["GIT_NO_REPLACE_OBJECTS"] = "1"
    environment["GIT_NO_LAZY_FETCH"] = "1"
    environment["GIT_LITERAL_PATHSPECS"] = "1"
    environment["GIT_CEILING_DIRECTORIES"] = str(root.parent)
    for role in ("AUTHOR", "COMMITTER"):
        environment[f"GIT_{role}_NAME"] = "Kora"
        environment[f"GIT_{role}_EMAIL"] = "service@kora.local"
        environment[f"GIT_{role}_DATE"] = "2000-01-01T00:00:00Z"
    if network:
        for key in ("HOME", "SSH_AUTH_SOCK"):
            if key in os.environ:
                environment[key] = os.environ[key]
        environment["GIT_SSH_COMMAND"] = "ssh -oBatchMode=yes"
        arguments = (
            "-c",
            "protocol.https.allow=always",
            "-c",
            "protocol.ssh.allow=always",
            *arguments,
        )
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


def _owned_file(path: Path, limit: int) -> bytes:
    if not canonical_path(path):
        raise WorktreeError()
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_size > limit
        ):
            raise WorktreeError()
        data = stream.read(limit + 1)
        if len(data) != info.st_size:
            raise WorktreeError()
        return data


@dataclass(frozen=True, slots=True, repr=False)
class PersonalRepository:
    project: RepositoryGrant
    source: Path
    parent: Path
    mirror: Path | None = None

    async def resolve(self, ref: str) -> str | None:
        if commit_id(ref):
            return ref if ref == self.project.rev else None
        if ref not in self.project.refs or not revision_name(ref):
            return None
        try:
            return await self._resolve(ref, asyncio.get_running_loop().time() + 55)
        except (OSError, WorktreeError, UnicodeError):
            return None

    async def _resolve(self, ref: str, deadline: float) -> str:
        stop = asyncio.Event()
        remote = self.project.upstream
        root = self.source
        if not canonical_path(root) or not (root / ".git").exists():
            raise WorktreeError()
        if remote is not None:
            if self.mirror is None or not valid_worktree_parent(self.mirror, root):
                raise WorktreeError()
            url = (
                (
                    await _git(
                        root,
                        "remote",
                        "get-url",
                        "--",
                        remote,
                        deadline=deadline,
                        stop=stop,
                    )
                )
                .decode()
                .rstrip("\n")
            )
            if not url.isprintable() or not url or url.startswith("-"):
                raise WorktreeError()
            root = self.mirror
            root.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            if not valid_worktree_parent(root.parent, self.source):
                raise WorktreeError()
            if not (root / "HEAD").exists():
                fmt = (
                    (
                        await _git(
                            self.source,
                            "rev-parse",
                            "--show-object-format",
                            deadline=deadline,
                            stop=stop,
                        )
                    )
                    .decode()
                    .strip()
                )
                if fmt not in ("sha1", "sha256"):
                    raise WorktreeError()
                staging = root.parent / f".{root.name}.{uuid4().hex}"
                staging.mkdir(mode=0o700)
                try:
                    await _git(
                        staging,
                        "init",
                        "--bare",
                        "--quiet",
                        "--object-format=" + fmt,
                        deadline=deadline,
                        stop=stop,
                    )
                    try:
                        staging.rename(root)
                    except OSError:
                        if not (root / "HEAD").exists():
                            raise WorktreeError() from None
                finally:
                    if staging.exists():
                        shutil.rmtree(staging, ignore_errors=True)
            if not valid_worktree_parent(root, self.source):
                raise WorktreeError()
            if (
                await _git(
                    root,
                    "rev-parse",
                    "--is-bare-repository",
                    deadline=deadline,
                    stop=stop,
                )
                != b"true\n"
            ):
                raise WorktreeError()
            if ref.startswith("refs/remotes/") and not ref.startswith(
                "refs/remotes/" + remote + "/"
            ):
                raise WorktreeError()
            branch = ref.removeprefix("refs/remotes/").removeprefix(remote + "/")
            source = (
                branch
                if branch == "HEAD" or branch.startswith("refs/heads/")
                else "refs/heads/" + branch
            )
            ref = "refs/kora/fetch/" + uuid4().hex
            await _git(
                root,
                "fetch",
                "--no-tags",
                "--no-write-fetch-head",
                "--no-recurse-submodules",
                "--",
                url,
                source + ":" + ref,
                deadline=deadline,
                stop=stop,
                network=True,
            )
        elif ref != "HEAD" and not ref.startswith("refs/"):
            ref = (
                "refs/remotes/" if ref.startswith("origin/") else "refs/heads/"
            ) + ref
        raw = await _git(
            root,
            "rev-parse",
            "--verify",
            "--end-of-options",
            ref + "^{commit}",
            deadline=deadline,
            stop=stop,
        )
        value = raw.decode("ascii").strip()
        if not commit_id(value):
            raise WorktreeError()
        if remote is not None:
            await _git(
                root, "update-ref", "-d", ref, value, deadline=deadline, stop=stop
            )
        return value

    def pinned(self, requested: str, revision: str) -> "PersonalRepository":
        if not commit_id(revision) or (commit_id(requested) and revision != requested):
            raise WorktreeError()
        root = (
            self.mirror
            if not commit_id(requested) and self.project.upstream
            else self.source
        )
        if root is None or not canonical_path(root):
            raise WorktreeError()
        return replace(self, project=replace(self.project, rev=revision), source=root)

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
        return cls(RepositoryGrant(source.name, rev, False, ("HEAD",)), source, parent)

    async def checkout(
        self, attempt: str, *, deadline: float, stop: asyncio.Event
    ) -> Path:
        if ATTEMPT.fullmatch(attempt) is None or not commit_id(self.project.rev):
            raise WorktreeError()
        revision = self.project.rev
        top = await _git(
            self.source,
            "rev-parse",
            "--absolute-git-dir" if self.source == self.mirror else "--show-toplevel",
            deadline=deadline,
            stop=stop,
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
        await self._check_binding(worktree, deadline=deadline, stop=stop)
        admin = await self._admin(worktree, deadline=deadline, stop=stop)
        with (admin / "kora-owner").open("xb") as stream:
            stream.write(self._identity(worktree, revision))
        return worktree

    def _identity(self, root: Path, revision: str) -> bytes:
        directory = root.lstat()
        pointer = (root / ".git").lstat()
        if (
            not stat.S_ISREG(pointer.st_mode)
            or pointer.st_nlink != 1
            or directory.st_uid != os.getuid()
        ):
            raise WorktreeError()
        return (
            f"{self.project.repo} {root.name} {directory.st_dev} "
            f"{directory.st_ino} {pointer.st_ino} {revision}"
        ).encode()

    async def _admin(self, root: Path, *, deadline: float, stop: asyncio.Event) -> Path:
        common = await _git(
            self.source,
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
            deadline=deadline,
            stop=stop,
        )
        admin = Path(os.fsdecode(common.removesuffix(b"\n"))) / "worktrees" / root.name
        if (
            not canonical_path(admin)
            or (admin / "locked").exists()
            or _owned_file(admin / "gitdir", 4096) != os.fsencode(root / ".git") + b"\n"
            or _owned_file(root / ".git", 4096)
            != b"gitdir: " + os.fsencode(admin) + b"\n"
        ):
            raise WorktreeError()
        return admin

    async def prune(
        self, attempt: str, patch_sha256: str | None, *, dry_run: bool
    ) -> bool:
        if not ATTEMPT.fullmatch(attempt):
            return False
        stop = asyncio.Event()
        deadline = asyncio.get_running_loop().time() + 20
        root = self.parent / ("kora-" + attempt)
        if not canonical_path(root):
            return False
        await self._check_binding(root, deadline=deadline, stop=stop)
        admin = await self._admin(root, deadline=deadline, stop=stop)
        head = (
            (
                await _git(
                    root, "rev-parse", "--verify", "HEAD", deadline=deadline, stop=stop
                )
            )
            .decode("ascii")
            .strip()
        )
        identity = self._identity(root, head)
        if not commit_id(head) or _owned_file(admin / "kora-owner", 512) != identity:
            return False
        branch = "refs/heads/kora/" + attempt
        change_ref = "refs/heads/kora/change/" + attempt
        patch = root.with_suffix(".patch")
        expected = [f"{branch} {head}  {root}"]
        change = None
        info = None
        if patch_sha256 is not None:
            data = _owned_file(patch, MAX_PATCH_BYTES)
            if sha256(data).hexdigest() != patch_sha256:
                return False
            evidence = _owned_file(admin / "kora-patch", 256).decode("ascii").split()
            info = patch.lstat()
            if len(evidence) != 4 or evidence[:3] != [
                str(info.st_dev),
                str(info.st_ino),
                patch_sha256,
            ]:
                return False
            if evidence[3] != "-":
                change = evidence[3]
                if not commit_id(change):
                    return False
                expected.append(f"{change_ref} {change}  ")
        elif os.path.lexists(patch) or (admin / "kora-patch").exists():
            return False
        refs = await _git(
            self.source,
            "for-each-ref",
            "--format=%(refname) %(objectname) %(symref) %(worktreepath)",
            branch,
            change_ref,
            deadline=deadline,
            stop=stop,
        )
        if sorted(refs.decode().splitlines()) != sorted(expected):
            return False
        if not dry_run:
            if self._identity(root, head) != identity:
                return False
            await _git(
                self.source,
                "worktree",
                "remove",
                "--force",
                "--",
                str(root),
                deadline=deadline,
                stop=stop,
            )
            await _git(
                self.source,
                "update-ref",
                "--no-deref",
                "-d",
                branch,
                head,
                deadline=deadline,
                stop=stop,
            )
            if change:
                await _git(
                    self.source,
                    "update-ref",
                    "--no-deref",
                    "-d",
                    change_ref,
                    change,
                    deadline=deadline,
                    stop=stop,
                )
            if info is not None and os.path.samestat(info, patch.lstat()):
                patch.unlink()
        return True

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

    async def _diff(
        self, tree: str, *options: str, deadline: float, stop: asyncio.Event
    ) -> bytes:
        return await _git(
            self.source,
            "diff",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            "--binary",
            "--no-renames",
            "--no-color",
            "--no-textconv",
            "--no-ext-diff",
            *options,
            self.project.rev,
            tree,
            "--",
            deadline=deadline,
            stop=stop,
            limit=MAX_PATCH_BYTES,
        )

    async def _change(
        self,
        attempt: str,
        tree: str,
        empty: bool,
        *,
        deadline: float,
        stop: asyncio.Event,
    ) -> VcsRef:
        if not ATTEMPT.fullmatch(attempt) or not commit_id(tree):
            raise WorktreeError()
        base = self.project.rev
        commit = base
        paths: list[str] = []
        stat_text = ""
        if not empty:
            commit = (
                (
                    await _git(
                        self.source,
                        "commit-tree",
                        tree,
                        "-p",
                        base,
                        "-m",
                        "Kora change " + attempt,
                        deadline=deadline,
                        stop=stop,
                    )
                )
                .decode("ascii")
                .strip()
            )
            raw = await self._diff(
                tree, "--name-only", "-z", deadline=deadline, stop=stop
            )
            paths = raw.decode().removesuffix("\0").split("\0")
            stat_text = (
                await self._diff(tree, "--stat=80", deadline=deadline, stop=stop)
            ).decode()
        try:
            return parse_vcs_ref(
                {
                    "repo": self.project.repo,
                    "branch": "kora/change/" + attempt,
                    "commit": commit,
                    "base_commit": base,
                    "changed_paths": paths,
                    "diff_stat": stat_text,
                    "pushed_by": {
                        "kind": "local_service",
                        "provider_instance": "git",
                        "stable_id": "kora",
                        "display_name": "Kora",
                    },
                }
            )
        except VcsRefValidationError:
            raise WorktreeError() from None

    async def publication_commit(
        self,
        change: VcsRef,
        patch: bytes,
        digest: str,
        *,
        deadline: float,
        stop: asyncio.Event,
    ) -> JsonObject:
        base = self.project.rev
        if (
            not patch
            or len(patch) > MAX_PATCH_BYTES
            or sha256(patch).hexdigest() != digest
            or change.repo != self.project.repo
            or change.base_commit != base
            or not change.changed_paths
            or change.commit == base
            or not valid_worktree_parent(self.parent, self.source)
        ):
            raise WorktreeError()
        attempt = change.branch.removeprefix("kora/change/")
        if not ATTEMPT.fullmatch(attempt):
            raise WorktreeError()
        objects = await _git(
            self.source,
            "rev-parse",
            "--path-format=absolute",
            "--git-path",
            "objects",
            deadline=deadline,
            stop=stop,
        )
        if (
            not objects.startswith(b"/")
            or objects.count(b"\n") != 1
            or not objects.endswith(b"\n")
        ):
            raise WorktreeError()
        with tempfile.TemporaryDirectory(dir=self.parent) as temporary:
            root = Path(temporary)

            async def run(*args: str, limit: int = 4096) -> bytes:
                return await _git(
                    root,
                    *args,
                    deadline=deadline,
                    stop=stop,
                    index=root / "index",
                    limit=limit,
                )

            await run("init", "--bare", "--template=")
            (root / "objects" / "info" / "alternates").write_bytes(objects)
            (root / "input.patch").write_bytes(patch)
            await run("read-tree", base)
            await run(
                "apply", "--cached", "--binary", "--whitespace=nowarn", "input.patch"
            )
            tree = (await run("write-tree")).decode("ascii").strip()
            message = "Kora change " + attempt
            commit = (
                (await run("commit-tree", tree, "-p", base, "-m", message))
                .decode("ascii")
                .strip()
            )
            if commit != change.commit:
                raise WorktreeError()
            raw = await run(
                "diff-tree",
                "-r",
                "--no-renames",
                "--no-abbrev",
                "--raw",
                "-z",
                base,
                tree,
                "--",
                limit=MAX_PATCH_BYTES,
            )
            entries = raw.removesuffix(b"\0").split(b"\0")
            if not raw or len(entries) > 512 or len(entries) % 2:
                raise WorktreeError()
            remaining = MAX_PATCH_BYTES
            changes: list[JsonValue] = []
            paths: list[str] = []
            for header, filename in zip(entries[::2], entries[1::2], strict=True):
                old, new, _, blob, kind = header.decode("ascii").split()
                mode = old[1:] if kind == "D" else new
                if mode not in ("100644", "100755") or kind not in ("A", "D", "M"):
                    raise WorktreeError()
                content = None
                if kind != "D":
                    data = await run("cat-file", "blob", blob, limit=max(1, remaining))
                    remaining -= len(data)
                    if remaining < 0:
                        raise WorktreeError()
                    content = b64encode(data).decode("ascii")
                paths.append(filename.decode())
                changes.append({"path": paths[-1], "mode": mode, "content": content})
            if paths != list(change.changed_paths):
                raise WorktreeError()
            signature: JsonObject = {
                "name": "Kora",
                "email": "service@kora.local",
                "date": "2000-01-01T00:00:00Z",
            }
            return {
                "base_commit": base,
                "tree": tree,
                "message": message + "\n",
                "author": signature,
                "committer": signature,
                "changes": changes,
            }

    async def verify_change(
        self, change: VcsRef, digest: str, *, deadline: float, stop: asyncio.Event
    ) -> "PersonalRepository":
        attempt = change.branch.removeprefix("kora/change/")
        if (
            not ATTEMPT.fullmatch(attempt)
            or change.repo != self.project.repo
            or change.base_commit != self.project.rev
            or not commit_id(change.commit)
        ):
            raise WorktreeError()
        ref = "refs/heads/kora/change/" + attempt
        actual = await _git(
            self.source, "rev-parse", "--verify", ref, deadline=deadline, stop=stop
        )
        if actual != change.commit.encode() + b"\n":
            raise WorktreeError()
        tree = (
            (
                await _git(
                    self.source,
                    "rev-parse",
                    "--verify",
                    change.commit + "^{tree}",
                    deadline=deadline,
                    stop=stop,
                )
            )
            .decode("ascii")
            .strip()
        )
        patch = await self._diff(tree, deadline=deadline, stop=stop)
        if sha256(patch).hexdigest() != digest or change != await self._change(
            attempt, tree, not patch, deadline=deadline, stop=stop
        ):
            raise WorktreeError()
        file = self.parent / ("kora-" + attempt + ".patch")
        if not valid_worktree_parent(self.parent, self.source) or not canonical_path(
            file
        ):
            raise WorktreeError()
        with os.fdopen(
            os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
        ) as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_size != len(patch)
                or stream.read(len(patch) + 1) != patch
            ):
                raise WorktreeError()
        return replace(self, project=replace(self.project, rev=change.commit))

    async def save_change(
        self, worktree: Path, *, deadline: float, stop: asyncio.Event, publish: bool
    ) -> tuple[bytes, VcsRef | None]:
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
            await run("add", "--all", "--", ".")
            tree = (await run("write-tree")).decode("ascii").strip()
            patch = await self._diff(tree, deadline=deadline, stop=stop)
            output = root / "changes.patch"
            output.write_bytes(patch)
            output.chmod(0o600)
            os.link(output, worktree.with_suffix(".patch"))
            change = None
            if publish:
                attempt = worktree.name.removeprefix("kora-")
                change = await self._change(
                    attempt, tree, not patch, deadline=deadline, stop=stop
                )
                await _git(
                    self.source,
                    "update-ref",
                    "refs/heads/" + change.branch,
                    change.commit,
                    "",
                    deadline=deadline,
                    stop=stop,
                )
            admin = await self._admin(worktree, deadline=deadline, stop=stop)
            info = output.lstat()
            with (admin / "kora-patch").open("xb") as stream:
                stream.write(
                    (
                        f"{info.st_dev} {info.st_ino} {sha256(patch).hexdigest()} "
                        f"{change.commit if change else '-'}"
                    ).encode()
                )
            return patch, change

    async def save_patch(
        self, worktree: Path, *, deadline: float, stop: asyncio.Event
    ) -> bytes:
        patch, _ = await self.save_change(
            worktree, deadline=deadline, stop=stop, publish=False
        )
        return patch
