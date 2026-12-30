import asyncio
import os
import stat
import sys
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic_ns

from kora.executor.launcher import LaunchSpec, ProcessLauncher
from kora.ir.agent_workspace import commit_id
from kora.plugins.vcs.git.environment import git_environment, trusted_options
from kora.plugins.vcs.git.personal import ATTEMPT, GIT, MAX_PATCH_BYTES, canonical_path


class Refused(Exception):
    pass


def read_patch(directory: Path, attempt: str) -> bytes:
    if not attempt.startswith("att_") or not ATTEMPT.fullmatch(attempt[4:]):
        raise Refused("Expected the public coding attempt ID.")
    info = directory.lstat()
    if (
        not canonical_path(directory)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise Refused("Use an absolute, private patch directory.")
    path = directory / f"kora-{attempt[4:]}.patch"
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
            or info.st_size > MAX_PATCH_BYTES
        ):
            raise Refused("Expected a private regular patch of at most 8 MiB.")
        patch = stream.read(MAX_PATCH_BYTES + 1)
        if len(patch) != info.st_size:
            raise Refused("Patch size changed.")
        return patch


async def resulting_tree(
    repo: Path, revision: str, directory: Path, patch: bytes
) -> str:
    objects = repo / ".git/objects"
    if (
        not commit_id(revision)
        or not canonical_path(objects)
        or "\n" in str(objects)
        or directory.is_relative_to(repo)
    ):
        raise Refused("Expected a separate local checkout and full commit ID.")
    env = git_environment(GIT, os.devnull, trusted_options(os.devnull, ()))
    env.update(GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_ALLOW_PROTOCOL="")
    deadline = monotonic_ns() + 30_000_000_000

    async def git(cwd: Path, *args: str, stdin: bytes | None = None) -> bytes:
        remaining = deadline - monotonic_ns()
        if remaining <= 0:
            raise Refused("Git verification timed out.")
        spec = LaunchSpec((GIT, *args), cwd, env, stdin, remaining, 8192, 4096)
        result = await ProcessLauncher().run(spec)
        if not result.succeeded or result.stdout_overflow or result.stderr:
            raise Refused("Git could not verify the checkout or apply the patch.")
        return result.stdout

    binding = await git(
        repo,
        "rev-parse",
        "--path-format=absolute",
        "--show-toplevel",
        "--git-path",
        "objects",
        "--verify",
        "HEAD^{commit}",
    )
    if binding != os.fsencode(f"{repo}\n{objects}\n{revision}\n"):
        raise Refused("Checkout root or HEAD differs from the requested base.")
    with TemporaryDirectory(dir=directory) as temporary:
        scratch = Path(temporary)
        fmt = "sha1" if len(revision) == 40 else "sha256"
        await git(
            scratch, "init", "-q", "--bare", "--template=", f"--object-format={fmt}"
        )
        (scratch / "objects/info/alternates").write_bytes(os.fsencode(objects) + b"\n")
        await git(scratch, "read-tree", revision)
        if patch:
            await git(scratch, "apply", "--cached", "--whitespace=nowarn", stdin=patch)
        tree = (await git(scratch, "write-tree")).decode("ascii").removesuffix("\n")
        if len(tree) != len(revision) or not commit_id(tree):
            raise Refused("Invalid Git tree ID.")
        return tree


def main(args: list[str]) -> None:
    match args:
        case ["inspect", attempt, revision, repo, directory]:
            expected = None
        case ["verify", attempt, revision, repo, directory, expected]:
            pass
        case _:
            raise Refused(
                "Usage: verify_patch.py inspect att_ID COMMIT CHECKOUT PATCH_DIR\n"
                "       verify_patch.py verify att_ID COMMIT CHECKOUT PATCH_DIR SHA256"
            )
    patch = read_patch(Path(directory), attempt)
    digest = sha256(patch).hexdigest()
    if expected is not None and digest != expected:
        raise Refused("Patch SHA-256 mismatch.")
    tree = asyncio.run(resulting_tree(Path(repo), revision, Path(directory), patch))
    status = "Patch applies" if patch else "Empty patch, no changes"
    sys.stdout.write(f"{status}\nSHA-256 {digest}\nTree {tree}\n")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Refused as error:
        raise SystemExit(str(error)) from None
    except (OSError, UnicodeError):
        raise SystemExit(
            "Cannot read the private patch or check the repository."
        ) from None
