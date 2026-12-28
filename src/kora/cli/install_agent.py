import hashlib
import json
import os
import re
import stat
import sys
import tarfile
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryFile
from typing import IO, BinaryIO, NoReturn
from uuid import uuid4

import httpx
import typer
from packaging.version import Version

from kora.cli.app import UNINSTALLED_VERSION, kora_version
from kora.cli.first_use import (
    CLAUDE_VERSION,
    CODEX_VERSION,
    PI_VERSION,
    Harness,
)
from kora.client.personal import state_root

RELEASES = "https://github.com/realkarych/kora/releases"
CHUNK = 1024 * 1024


@dataclass(frozen=True, slots=True)
class Distribution:
    url: str
    size: int
    digest: str
    member: str | None
    binary_size: int
    binary_digest: str


CODEX_HOST = Distribution(
    f"https://github.com/openai/codex/releases/download/rust-v{CODEX_VERSION}/"
    "codex-code-mode-host-aarch64-apple-darwin.tar.gz",
    21049193,
    "46ae079ac2362fe08aa1d9b54fc14e72c90f7986a7933665a67f1b1f963b7839",
    "codex-code-mode-host-aarch64-apple-darwin",
    59678976,
    "688664cd7a94fd10e14f5620356fef2114141ddd419e0da50c7d6aacffd332cf",
)

CLAUDE_SIZE = 267956720
CLAUDE_SHA256 = "5262ce9de86243fed0d21edc39b271555d56780d0112e2b194439fe1c6662d37"

DISTRIBUTIONS = {
    "claude": Distribution(
        f"https://downloads.claude.ai/claude-code-releases/{CLAUDE_VERSION}/darwin-arm64/claude",
        CLAUDE_SIZE,
        CLAUDE_SHA256,
        None,
        CLAUDE_SIZE,
        CLAUDE_SHA256,
    ),
    "codex": Distribution(
        f"https://github.com/openai/codex/releases/download/rust-v{CODEX_VERSION}/"
        "codex-aarch64-apple-darwin.tar.gz",
        119935290,
        "284f2bc9c57035c21502ccbec64ffee0f3b10f869f84c639b2cfaf636c9bfb60",
        "codex-aarch64-apple-darwin",
        298985840,
        "dff4bebb18d09865a49a8175b4872cbeebeef752e60cdce0d061fa94ad5ab7bf",
    ),
    "pi": Distribution(
        f"https://github.com/earendil-works/pi/releases/download/v{PI_VERSION}/"
        "pi-darwin-arm64.tar.gz",
        48220918,
        "f62b267c3f5a47b5cf2c560f883b599f530be1729e5a33b4df4769e9b32b1f8f",
        "pi/pi",
        103773026,
        "853d4f2c3669741e9f801e2ab2946746123df5991ec258e2d4bb3ec65c41dfde",
    ),
}


def _fail(message: str, as_json: bool) -> NoReturn:
    typer.echo(json.dumps({"error": message}) if as_json else message, err=not as_json)
    raise typer.Exit(1)


def _bounded(response: httpx.Response, limit: int, deadline: float) -> Iterator[bytes]:
    response.raise_for_status()
    if response.headers.get("Content-Encoding", "identity") != "identity":
        raise ValueError("Unexpected encoding")
    for data in response.iter_raw():
        limit -= len(data)
        if limit < 0 or time.monotonic() >= deadline:
            raise ValueError("Download limit exceeded")
        yield data


def _download(client: httpx.Client, package: Distribution) -> Iterator[bytes]:
    deadline = time.monotonic() + 300
    url = httpx.URL(package.url)
    for attempt in range(2):
        with client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as r:
            if attempt == 0 and r.is_redirect:
                url = httpx.URL(r.headers.get("Location", ""))
                if (
                    package.member is None
                    or url.scheme != "https"
                    or url.host != "release-assets.githubusercontent.com"
                    or url.port is not None
                    or url.userinfo
                ):
                    raise ValueError("Unexpected release destination")
                continue
            yield from _bounded(r, package.size, deadline)
            return


def _copy_binary(source: IO[bytes], target: BinaryIO, package: Distribution) -> None:
    digest = hashlib.sha256()
    while data := source.read(CHUNK):
        target.write(data)
        digest.update(data)
    if (
        target.tell() != package.binary_size
        or digest.hexdigest() != package.binary_digest
    ):
        raise ValueError("Incorrect executable")


def _extract(source: BinaryIO, target: BinaryIO, package: Distribution) -> None:
    if package.member is None:
        _copy_binary(source, target, package)
        return
    with tarfile.open(fileobj=source, mode="r:gz") as archive:
        member = archive.getmember(package.member)
        if not member.isfile() or member.size != package.binary_size:
            raise ValueError("Unexpected archive member")
        stream = archive.extractfile(member)
        if stream is None:
            raise ValueError("Missing executable")
        with stream:
            _copy_binary(stream, target, package)


def _installed(root: int, name: str, package: Distribution) -> bool:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as binary:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o022
            or not info.st_mode & stat.S_IXUSR
            or info.st_size != package.binary_size
            or hashlib.file_digest(binary, "sha256").hexdigest()
            != package.binary_digest
        ):
            raise ValueError("Refusing to replace an existing file")
    return True


def install(client: httpx.Client, root: int, name: str, package: Distribution) -> None:
    if _installed(root, name, package):
        return
    with TemporaryFile() as source:
        digest = hashlib.sha256()
        for data in _download(client, package):
            source.write(data)
            digest.update(data)
        if source.tell() != package.size or digest.hexdigest() != package.digest:
            raise ValueError("Incorrect download")
        source.seek(0)
        stage = f".install-{uuid4().hex}"
        fd = os.open(stage, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=root)
        try:
            with os.fdopen(fd, "wb") as target:
                _extract(source, target, package)
                target.flush()
                os.fchmod(fd, 0o500)
            os.link(
                stage, name, src_dir_fd=root, dst_dir_fd=root, follow_symlinks=False
            )
        finally:
            os.unlink(stage, dir_fd=root)


def install_agent_command(
    environment: Mapping[str, str], agent: str, as_json: bool
) -> None:
    if agent not in ("claude", "codex", "pi"):
        _fail("Choose claude, codex or pi.", as_json)
    if sys.platform != "darwin" or os.uname().machine != "arm64":
        _fail(
            "kora install-agent requires macOS on Apple silicon. Otherwise use PATH.",
            as_json,
        )
    harness = Harness(agent)
    directory = (Path(environment.get("HOME", "")) / harness.location).parent
    try:
        with (
            state_root(directory, create=True) as root,
            httpx.Client(trust_env=False, timeout=30) as client,
        ):
            install(client, root, agent, DISTRIBUTIONS[agent])
            if agent == "codex":
                install(client, root, "codex-code-mode-host", CODEX_HOST)
    except (OSError, ValueError, KeyError, EOFError, httpx.HTTPError, tarfile.TarError):
        host = "downloads.claude.ai" if agent == "claude" else "GitHub"
        _fail(
            f"Could not verify or install {agent} {harness.version}. "
            f"Check {host} access and $HOME/{harness.location}. "
            "Existing files are never replaced.",
            as_json,
        )
    command = harness.login_command
    result = {"agent": agent, "version": harness.version, "login": command}
    typer.echo(
        json.dumps(result)
        if as_json
        else f"Verified {agent} {harness.version}. Sign in separately with {command}"
    )


def latest_release(client: httpx.Client) -> str | None:
    response = client.head(f"{RELEASES}/latest", follow_redirects=False)
    target = response.headers.get("Location")
    if response.status_code != 302 or not target:
        raise ValueError("Unexpected release response")
    if target == RELEASES:
        return None
    prefix = f"{RELEASES}/tag/v"
    version = target.removeprefix(prefix)
    if not target.startswith(prefix) or not re.fullmatch(
        r"(0|[1-9][0-9]{0,8})(\.(0|[1-9][0-9]{0,8})){2}", version
    ):
        raise ValueError("Invalid stable release")
    return version


def upgrade_hint(prefix: Path, home: Path) -> str:
    if prefix.is_relative_to(home / ".kora-homebrew"):
        return "brew upgrade realkarych/tap/kora"
    if prefix == Path("/usr/lib/kora/runtime"):
        return "sudo apt update && sudo apt install --only-upgrade kora"
    return f"Download and verify the archive for your platform at {RELEASES}."


def update_command(environment: Mapping[str, str], as_json: bool) -> None:
    current = kora_version()
    try:
        with httpx.Client(trust_env=False, timeout=10) as client:
            latest = latest_release(client)
    except (ValueError, httpx.HTTPError, OSError):
        _fail(f"Could not check GitHub Releases. See {RELEASES}.", as_json)
    if latest is None:
        message = "No public stable release is available."
    elif current == UNINSTALLED_VERSION or Version(current) < Version(latest):
        message = upgrade_hint(Path(sys.prefix), Path(environment.get("HOME", "")))
    else:
        message = "No newer stable release is available."
    result = {"current": current, "latest": latest, "advice": message}
    typer.echo(
        json.dumps(result)
        if as_json
        else f"kora {current} (latest {latest or 'unknown'}). {message}"
    )
