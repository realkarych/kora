import hashlib
import io
import json
import os
import stat
import tarfile
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from kora.__main__ import main
from kora.cli.first_use import Harness
from kora.cli.install_agent import (
    CODEX_HOST,
    DISTRIBUTIONS,
    RELEASES,
    Distribution,
    install,
    latest_release,
    upgrade_hint,
)
from kora.plugins.harness.claude.personal import DARWIN_ARM64 as CLAUDE
from kora.plugins.harness.codex.personal import (
    CODEX_HOST_BYTES,
    CODEX_HOST_NAME,
    CODEX_HOST_SHA256,
)
from kora.plugins.harness.codex.personal import DARWIN_ARM64 as CODEX
from kora.plugins.harness.pi.personal import DARWIN_ARM64 as PI

CONTENT = b"fixture executable"
TARGET = "https://release-assets.githubusercontent.com/download"


@pytest.fixture
def directory(tmp_path: Path) -> Iterator[int]:
    root = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield root
    finally:
        os.close(root)


def distribution() -> tuple[Distribution, bytes]:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as archive:
        for name in ("pi/index.js", "pi/pi"):
            item = tarfile.TarInfo(name)
            item.size = len(CONTENT)
            archive.addfile(item, io.BytesIO(CONTENT))
    data = raw.getvalue()
    return Distribution(
        DISTRIBUTIONS["pi"].url,
        len(data),
        hashlib.sha256(data).hexdigest(),
        "pi/pi",
        len(CONTENT),
        hashlib.sha256(CONTENT).hexdigest(),
    ), data


def test_downloaded_executable_must_match_the_personal_runtime_pin() -> None:
    trusted = {"claude": CLAUDE, "codex": CODEX, "pi": PI}

    pins = {agent: package.binary_digest for agent, package in DISTRIBUTIONS.items()}

    assert pins == trusted
    assert CODEX_HOST.binary_digest == CODEX_HOST_SHA256
    assert CODEX_HOST.binary_size == CODEX_HOST_BYTES
    assert CODEX_HOST.member == f"{CODEX_HOST_NAME}-aarch64-apple-darwin"
    assert CODEX_HOST.url.endswith(f"/{CODEX_HOST.member}.tar.gz")


def test_installs_one_member_and_reuses_it_without_network(
    directory: int, tmp_path: Path
) -> None:
    package, data = distribution()
    requests: list[httpx.Request] = []

    def serve(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if str(request.url) == package.url:
            return httpx.Response(302, headers={"Location": TARGET})
        return httpx.Response(200, stream=httpx.ByteStream(data))

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        install(client, directory, "pi", package)
        install(client, directory, "pi", package)

    assert [str(request.url) for request in requests] == [package.url, TARGET]
    assert all("authorization" not in r.headers for r in requests)
    binary = tmp_path / "pi"
    assert list(tmp_path.iterdir()) == [binary]
    assert stat.S_IMODE(binary.stat().st_mode) == 0o500
    assert binary.read_bytes() == CONTENT


@pytest.mark.parametrize("change", ["size", "digest", "binary_size", "binary_digest"])
def test_rejects_wrong_archive_or_executable_and_removes_partial_files(
    directory: int, tmp_path: Path, change: str
) -> None:
    package, data = distribution()
    changed = {
        "size": replace(package, size=package.size - 1),
        "digest": replace(package, digest="0" * 64),
        "binary_size": replace(package, binary_size=1),
        "binary_digest": replace(package, binary_digest="0" * 64),
    }[change]
    transport = httpx.MockTransport(
        lambda _: httpx.Response(200, stream=httpx.ByteStream(data))
    )

    with (
        httpx.Client(transport=transport) as client,
        pytest.raises(ValueError, match="Download limit|Incorrect|Unexpected archive"),
    ):
        install(client, directory, "pi", changed)

    assert list(tmp_path.iterdir()) == []


def test_refuses_an_unexpected_asset_host(directory: int, tmp_path: Path) -> None:
    package, _ = distribution()
    calls: list[httpx.URL] = []

    def serve(request: httpx.Request) -> httpx.Response:
        calls.append(request.url)
        return httpx.Response(302, headers={"Location": "https://other.invalid/pi"})

    with (
        httpx.Client(transport=httpx.MockTransport(serve)) as client,
        pytest.raises(ValueError, match="Unexpected release destination"),
    ):
        install(client, directory, "pi", package)

    assert calls == [httpx.URL(package.url)]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("symlink", [True, False])
def test_install_never_replaces_a_preexisting_file(
    directory: int, tmp_path: Path, symlink: bool
) -> None:
    package, _ = distribution()
    binary = tmp_path / "pi"
    original = tmp_path / "original" if symlink else binary
    original.write_bytes(b"old")
    if symlink:
        binary.symlink_to(original)
    transport = httpx.MockTransport(lambda _: pytest.fail("unexpected download"))

    with (
        httpx.Client(transport=transport) as client,
        pytest.raises((OSError, ValueError)),
    ):
        install(client, directory, "pi", package)

    assert binary.is_symlink() == symlink
    assert binary.read_bytes() == b"old"


@pytest.mark.parametrize(
    ("location", "expected"),
    [(RELEASES, None), (f"{RELEASES}/tag/v1.0.9", "1.0.9")],
)
def test_update_uses_only_a_public_head_request(
    location: str, expected: str | None
) -> None:
    requests: list[httpx.Request] = []

    def serve(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(302, headers={"Location": location})

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        latest = latest_release(client)

    assert latest == expected
    assert len(requests) == 1
    assert requests[0].method == "HEAD"
    assert str(requests[0].url) == f"{RELEASES}/latest"


@pytest.mark.parametrize(
    "location",
    ["https://example.invalid/tag/v1.2.3", f"{RELEASES}/tag/v1.2.3-alpha"],
)
def test_update_rejects_other_release_destinations(location: str) -> None:
    transport = httpx.MockTransport(
        lambda _: httpx.Response(302, headers={"Location": location})
    )

    with (
        httpx.Client(transport=transport) as client,
        pytest.raises(ValueError, match="Invalid stable release"),
    ):
        latest_release(client)


def test_upgrade_instructions_follow_the_installation(tmp_path: Path) -> None:
    brew = tmp_path / ".kora-homebrew/kora-sample/runtime"
    apt = Path("/usr/lib/kora/runtime")

    advice = [upgrade_hint(prefix, tmp_path) for prefix in (brew, apt, tmp_path)]

    assert advice[0] == "brew upgrade realkarych/tap/kora"
    assert "apt install --only-upgrade kora" in advice[1]
    assert RELEASES in advice[2]


def test_install_agent_requires_an_explicit_supported_name(
    capsys: pytest.CaptureFixture[str],
) -> None:
    arguments = ["install-agent", "unknown", "--json"]

    result = main(arguments, {})

    assert result == 1
    assert json.loads(capsys.readouterr().out) == {
        "error": "Choose claude, codex or pi."
    }


def test_claude_installs_native_binary_once_and_reports_pinned_login(
    directory: int, tmp_path: Path
) -> None:
    pin = DISTRIBUTIONS["claude"]
    digest = hashlib.sha256(CONTENT).hexdigest()
    package = replace(
        pin,
        size=len(CONTENT),
        binary_size=len(CONTENT),
        digest=digest,
        binary_digest=digest,
    )
    calls: list[httpx.Request] = []

    def serve(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, stream=httpx.ByteStream(CONTENT))

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        install(client, directory, "claude", package)
        install(client, directory, "claude", package)

    (request,) = calls
    assert request.method == "GET"
    assert "authorization" not in request.headers
    assert (
        str(request.url)
        == "https://downloads.claude.ai/claude-code-releases/2.1.302/darwin-arm64/claude"
    )
    assert pin.size == pin.binary_size == 267956720
    assert pin.digest == pin.binary_digest == CLAUDE
    assert (
        Harness("claude").login_command
        == '"$HOME/.local/share/kora/claude/2.1.302/claude" auth login'
    )
    (binary,) = tmp_path.iterdir()
    assert binary.name == "claude"
    assert binary.read_bytes() == CONTENT
    assert stat.S_IMODE(binary.stat().st_mode) == 0o500


@pytest.mark.parametrize("fault", ["digest", "truncated", "oversize", "redirect"])
def test_claude_refuses_unverified_download(
    directory: int, tmp_path: Path, fault: str
) -> None:
    digest = hashlib.sha256(CONTENT).hexdigest()
    package = replace(
        DISTRIBUTIONS["claude"],
        size=len(CONTENT),
        binary_size=len(CONTENT),
        digest=digest,
        binary_digest=digest,
    )
    calls: list[str] = []

    def serve(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if fault == "redirect":
            return httpx.Response(302, headers={"Location": TARGET})
        data = {
            "digest": CONTENT.upper(),
            "truncated": CONTENT[:-1],
            "oversize": CONTENT + b"x",
        }[fault]
        return httpx.Response(200, stream=httpx.ByteStream(data))

    with (
        httpx.Client(transport=httpx.MockTransport(serve)) as client,
        pytest.raises(
            ValueError, match="Incorrect download|Download limit|Unexpected release"
        ),
    ):
        install(client, directory, "claude", package)

    assert calls == [package.url]
    assert not list(tmp_path.iterdir())


def test_claude_command_refuses_an_existing_unverified_file(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path.resolve()
    binary = home / Harness("claude").location
    binary.parent.mkdir(parents=True, mode=0o700)
    binary.write_bytes(CONTENT)
    binary.chmod(0o500)

    result = main(["install-agent", "claude", "--json"], {"HOME": str(home)})
    out, err = capfd.readouterr()

    assert result == 1
    assert not err
    failure = json.loads(out)["error"]
    if os.uname().sysname == "Darwin" and os.uname().machine == "arm64":
        assert "claude 2.1.302" in failure
        assert "downloads.claude.ai" in failure
    else:
        assert "Apple silicon" in failure
    assert str(home) not in failure
    assert binary.read_bytes() == CONTENT
