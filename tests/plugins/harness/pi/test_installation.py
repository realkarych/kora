import hashlib
import json
import os
from pathlib import Path

import pytest

from kora.plugins.harness.pi.installation import (
    InstallationRefused,
    verify_mcp_witness_installation,
    verify_pi_installation,
)
from kora.protocols.time import SystemClock
from scripts.ci.pi_sdk_manifest import write_manifest


def _create_kit(root: Path, *, mcp_witness: bool = False) -> str:
    installed = root / "installed"
    dist = installed / "bridge" / "dist"
    dist.mkdir(parents=True, mode=0o700)
    node = installed / "node"
    node.write_bytes(b"#!/bin/sh\n")
    node.chmod(0o700)
    (dist / "bridge.js").write_bytes(b"export {}\n")
    (dist / "bridge.js").chmod(0o600)
    if mcp_witness:
        entry = dist / "mcp_witness_entry.js"
        entry.write_bytes(b"export {}\n")
        entry.chmod(0o600)
        fixture = installed / "fixture"
        fixture.mkdir(mode=0o700)
        peer = fixture / "mcp_witness_peer.py"
        peer.write_bytes(b"print('ok')\n")
        peer.chmod(0o600)
    else:
        entry = dist / "standard_entry.js"
        entry.write_bytes(b"export {}\n")
        entry.chmod(0o600)
    for directory in sorted(
        (path for path in root.rglob("*") if path.is_dir()),
        reverse=True,
    ):
        directory.chmod(0o700)
    root.chmod(0o700)
    digest = write_manifest(root)
    (root / "manifest.json").chmod(0o600)
    return digest


def _kit_with_directories(root: Path, names: list[str]) -> str:
    _create_kit(root)
    manifest = root / "manifest.json"
    records: list[dict[str, str | int]] = json.loads(manifest.read_bytes())
    records.extend({"kind": "directory", "path": name} for name in names)
    payload = json.dumps(records).encode()
    manifest.write_bytes(payload)
    return hashlib.sha256(payload).hexdigest()


def test_manifest_preserves_literal_names_at_maximum_depth(tmp_path: Path) -> None:
    root = tmp_path.resolve() / "literal"
    names = ["d/" * depth + "d" for depth in range(31)]
    names.append("d/" * 31 + "C:\\.hidden ... \x7f\x80∕file")
    digest = _kit_with_directories(root, names)
    for name in names:
        (root / "installed" / name).mkdir(mode=0o700)
    clock = SystemClock()
    cutoff = clock.monotonic_ns() + 5_000_000_000

    kit = verify_pi_installation(root, cutoff, clock, expected_digest=digest)
    kit.recheck(cutoff, clock)

    assert set(names) <= kit.stamps.keys()


class _CountingClock(SystemClock):
    reads = 0

    def monotonic_ns(self) -> int:
        self.reads += 1
        return self.reads


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("", id="empty"),
        pytest.param("/a", id="absolute"),
        pytest.param("//a", id="double-root"),
        pytest.param("a/", id="trailing-slash"),
        pytest.param("a//b", id="empty-part"),
        pytest.param(".", id="dot"),
        pytest.param("./a", id="leading-dot"),
        pytest.param("a/./b", id="dot-part"),
        pytest.param("a/../b", id="parent-part"),
        pytest.param("a/\x00b", id="nul"),
        pytest.param("a/\x01b", id="control"),
        pytest.param("a/b\x1f", id="last-control"),
        pytest.param("d/" * 32 + "d", id="33-parts"),
        pytest.param("a" * 1025, id="1025-characters"),
        pytest.param("bridge", id="duplicate"),
    ],
)
def test_manifest_refuses_invalid_names_before_walking_files(
    tmp_path: Path, name: str
) -> None:
    root = tmp_path.resolve() / "invalid"
    digest = _kit_with_directories(root, [name])
    clock = _CountingClock()

    with pytest.raises(InstallationRefused, match="pi_installation_refused"):
        verify_pi_installation(root, 100, clock, expected_digest=digest)

    assert clock.reads == 1


def test_verify_standard_installation_and_require_file(tmp_path: Path) -> None:
    root = tmp_path.resolve() / "standard"
    root.mkdir(mode=0o700)
    digest = _create_kit(root)
    bridge_hash = hashlib.sha256(b"export {}\n").hexdigest()
    clock = SystemClock()
    cutoff = clock.monotonic_ns() + 5_000_000_000

    kit = verify_pi_installation(root, cutoff, clock, expected_digest=digest)
    kit.require_file("bridge/dist/bridge.js", bridge_hash)
    kit.recheck(cutoff, clock)

    assert kit.node == root / "installed" / "node"
    assert kit.bridge == root / "installed" / "bridge" / "dist" / "standard_entry.js"
    with pytest.raises(InstallationRefused, match="pi_installation_refused"):
        kit.require_file("bridge/dist/bridge.js", "0" * 64)
    with pytest.raises(InstallationRefused, match="pi_installation_refused"):
        kit.require_file("bridge/dist", bridge_hash)
    with pytest.raises(InstallationRefused, match="pi_installation_refused"):
        kit.recheck_mcp_peer(cutoff, clock)


def test_verify_mcp_witness_installation_and_recheck_peer(tmp_path: Path) -> None:
    root = tmp_path.resolve() / "witness"
    root.mkdir(mode=0o700)
    digest = _create_kit(root, mcp_witness=True)
    clock = SystemClock()
    cutoff = clock.monotonic_ns() + 5_000_000_000

    kit = verify_mcp_witness_installation(root, digest, cutoff, clock)
    peer = kit.recheck_mcp_peer(cutoff, clock)
    (root / "installed" / "fixture" / "mcp_witness_peer.py").write_bytes(b"tampered\n")

    assert kit.bridge == root / "installed" / "bridge" / "dist" / "mcp_witness_entry.js"
    assert peer == root / "installed" / "fixture" / "mcp_witness_peer.py"
    with pytest.raises(InstallationRefused, match="pi_installation_refused"):
        kit.recheck_mcp_peer(cutoff, clock)
    with pytest.raises(InstallationRefused, match="pi_installation_refused"):
        verify_pi_installation(root, cutoff, clock, expected_digest=digest)


@pytest.mark.parametrize(
    "mutation",
    [
        "bad-digest-format",
        "wrong-manifest-digest",
        "parent-node-modules",
        "extra-file",
        "non-executable-node",
        "expired-clock",
        "group-writable",
    ],
    ids=[
        "bad-digest-format",
        "wrong-manifest-digest",
        "parent-node-modules",
        "extra-file",
        "non-executable-node",
        "expired-clock",
        "group-writable",
    ],
)
def test_verify_installation_refuses_tampering_and_policy_violations(
    tmp_path: Path, mutation: str
) -> None:
    root = tmp_path.resolve() / "mutated"
    root.mkdir(mode=0o700)
    digest = _create_kit(root)
    clock = SystemClock()
    cutoff = clock.monotonic_ns() + 5_000_000_000
    expected: str | None = digest
    if mutation == "bad-digest-format":
        expected = "not-a-digest"
    elif mutation == "wrong-manifest-digest":
        expected = "0" * 64
    elif mutation == "parent-node-modules":
        (root.parent / "node_modules").mkdir()
    elif mutation == "extra-file":
        (root / "installed" / "extra.txt").write_bytes(b"unexpected")
    elif mutation == "non-executable-node":
        (root / "installed" / "node").chmod(0o600)
    elif mutation == "expired-clock":
        cutoff = clock.monotonic_ns() - 1
    elif mutation == "group-writable":
        (root / "installed" / "bridge" / "dist" / "bridge.js").chmod(0o620)

    with pytest.raises(InstallationRefused, match="pi_installation_refused"):
        verify_pi_installation(root, cutoff, clock, expected_digest=expected)


def test_recheck_refuses_post_verification_mutation(tmp_path: Path) -> None:
    root = tmp_path.resolve() / "recheck"
    root.mkdir(mode=0o700)
    digest = _create_kit(root)
    clock = SystemClock()
    cutoff = clock.monotonic_ns() + 5_000_000_000
    kit = verify_pi_installation(root, cutoff, clock, expected_digest=digest)

    (root / "installed" / "bridge" / "dist" / "bridge.js").write_bytes(b"changed\n")

    with pytest.raises(InstallationRefused, match="pi_installation_refused"):
        kit.recheck(cutoff, clock)


def test_recheck_refuses_changed_nested_mode_without_updating_stamps(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve() / "mode"
    digest = _create_kit(root)
    clock = SystemClock()
    cutoff = clock.monotonic_ns() + 5_000_000_000
    kit = verify_pi_installation(root, cutoff, clock, expected_digest=digest)
    stamps = kit.stamps.copy()

    kit.recheck(cutoff, clock)
    (root / "installed" / "bridge" / "dist" / "bridge.js").chmod(0o400)

    with pytest.raises(InstallationRefused, match="pi_installation_refused"):
        kit.recheck(cutoff, clock)
    assert kit.stamps == stamps


@pytest.mark.parametrize(
    "change", ["symlink", "hardlink", "fifo", "replacement", "same-size", "missing"]
)
def test_recheck_refuses_changed_nested_file(tmp_path: Path, change: str) -> None:
    root = tmp_path.resolve() / "kit"
    digest = _create_kit(root)
    clock = SystemClock()
    cutoff = clock.monotonic_ns() + 5_000_000_000
    kit = verify_pi_installation(root, cutoff, clock, expected_digest=digest)
    stamps = kit.stamps.copy()
    member = kit.bridge
    sibling = tmp_path / "outside"

    if change == "hardlink":
        sibling.hardlink_to(member)
    elif change == "same-size":
        member.write_bytes(b"export []\n")
        os.utime(member, (1, 1))
    else:
        member.rename(sibling)
        if change == "symlink":
            member.symlink_to(sibling)
        elif change == "fifo":
            os.mkfifo(member, 0o600)
        elif change == "replacement":
            member.write_bytes(sibling.read_bytes())
            member.chmod(0o600)

    with pytest.raises(InstallationRefused, match="pi_installation_refused"):
        kit.recheck(cutoff, clock)
    assert kit.stamps == stamps


def test_recheck_enforces_deadline_during_inventory(tmp_path: Path) -> None:
    root = tmp_path.resolve() / "kit"
    digest = _create_kit(root)
    clock = _CountingClock()
    kit = verify_pi_installation(root, 100, clock, expected_digest=digest)
    cutoff = clock.reads + len(kit.entries)

    with pytest.raises(InstallationRefused, match="pi_installation_refused"):
        kit.recheck(cutoff, clock)

    assert clock.reads == cutoff
    kit.recheck(100, clock)
