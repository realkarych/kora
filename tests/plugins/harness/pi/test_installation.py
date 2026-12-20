import hashlib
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
