import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from kora.plugins.runtime.docker import (
    BindingCorruptError,
    BindingKey,
    BindingMismatchError,
    BindingRegistry,
    BindingState,
    CleanupRefusedError,
    TerminationEvidence,
)

DIGEST_IMAGE = "sha256:" + "1" * 64
DIGEST_REQUEST = "sha256:" + "2" * 64
CONTAINER_ID = "3" * 64
OTHER_CONTAINER_ID = "4" * 64
LABELS_DIGEST = "5" * 64
NONCE = "0123456789abcdef0123456789abcdef"


def _make_key(**overrides: object) -> BindingKey:
    base = BindingKey(
        attempt_id="attempt-1",
        execution_domain_id="domain-1",
        worker_id="worker-1",
        incarnation_id="inc-1",
        lease_epoch=7,
        dispatcher_id="dispatcher-1",
        request_digest=DIGEST_REQUEST,
    )
    return replace(base, **overrides) if overrides else base


def _make_evidence(
    *,
    container_id: str = CONTAINER_ID,
    started_at: str = "2026-12-19T21:00:00Z",
    oom_killed: bool = False,
) -> TerminationEvidence:
    return TerminationEvidence(
        container_id=container_id,
        started_at=started_at,
        finished_at="2026-12-19T21:00:05Z",
        exit_code=137,
        oom_killed=oom_killed,
        restart_count=0,
        cgroup_absent=True,
        image_digest=DIGEST_IMAGE,
        labels_digest=LABELS_DIGEST,
        verified_at="2026-12-19T21:00:06Z",
    )


def test_registry_durability_across_reopen(tmp_path: Path) -> None:
    root = tmp_path / "bindings"
    key = _make_key()
    first = BindingRegistry(root)

    reserved = first.reserve(
        key,
        image_digest=DIGEST_IMAGE,
        volume_id=key.volume_name(),
        labels_digest=LABELS_DIGEST,
        nonce=NONCE,
    )
    created = first.record_created(key, container_id=CONTAINER_ID)
    running = first.record_running(
        key, container_id=CONTAINER_ID, started_at="2026-12-19T21:00:00Z"
    )
    evidence = _make_evidence(oom_killed=True)
    terminated = first.record_terminated(key, evidence)
    cleaned = first.record_cleaned(key)
    reopened = BindingRegistry(root).get(key)

    assert reserved.state == BindingState.CREATING
    assert created.state == BindingState.CREATED
    assert running.state == BindingState.RUNNING
    assert terminated.state == BindingState.TERMINATED
    assert terminated.termination is not None
    assert terminated.termination.oom_killed is True
    assert cleaned.state == BindingState.CLEANED
    assert reopened == cleaned
    assert [p for p in root.iterdir() if ".tmp-" in p.name] == []


def test_reserve_is_idempotent_and_refuses_identity_drift(tmp_path: Path) -> None:
    registry = BindingRegistry(tmp_path / "bindings")
    key = _make_key()
    initial = registry.reserve(
        key,
        image_digest=DIGEST_IMAGE,
        volume_id=key.volume_name(),
        labels_digest=LABELS_DIGEST,
        nonce=NONCE,
    )

    repeated = registry.reserve(
        key,
        image_digest=DIGEST_IMAGE,
        volume_id=key.volume_name(),
        labels_digest=LABELS_DIGEST,
        nonce=NONCE,
    )

    assert repeated == initial
    with pytest.raises(BindingMismatchError, match="existing_binding_differs"):
        registry.reserve(
            key,
            image_digest="sha256:" + "9" * 64,
            volume_id=key.volume_name(),
            labels_digest=LABELS_DIGEST,
            nonce=NONCE,
        )


def test_cleanup_refused_before_durable_termination_evidence(tmp_path: Path) -> None:
    registry = BindingRegistry(tmp_path / "bindings")
    key = _make_key()

    with pytest.raises(CleanupRefusedError, match="binding_not_found"):
        registry.require_cleanup_allowed(key)
    registry.reserve(
        key,
        image_digest=DIGEST_IMAGE,
        volume_id=key.volume_name(),
        labels_digest=LABELS_DIGEST,
        nonce=NONCE,
    )
    with pytest.raises(CleanupRefusedError, match="termination_not_recorded"):
        registry.require_cleanup_allowed(key)
    registry.record_created(key, container_id=CONTAINER_ID)
    with pytest.raises(CleanupRefusedError, match="termination_not_recorded"):
        registry.record_cleaned(key)
    registry.record_running(
        key, container_id=CONTAINER_ID, started_at="2026-12-19T21:00:00Z"
    )

    with pytest.raises(CleanupRefusedError, match="termination_not_recorded"):
        registry.require_cleanup_allowed(key)


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("attempt_id", "attempt-2"),
        ("execution_domain_id", "domain-2"),
        ("worker_id", "worker-2"),
        ("incarnation_id", "inc-2"),
        ("lease_epoch", 8),
        ("dispatcher_id", "dispatcher-2"),
        ("request_digest", "sha256:" + "f" * 64),
    ],
)
def test_key_mismatch_refused_on_recovery(
    tmp_path: Path, field_name: str, value: object
) -> None:
    root = tmp_path / "bindings"
    registry = BindingRegistry(root)
    original_key = _make_key()
    registry.reserve(
        original_key,
        image_digest=DIGEST_IMAGE,
        volume_id=original_key.volume_name(),
        labels_digest=LABELS_DIGEST,
        nonce=NONCE,
    )
    other_key = _make_key(**{field_name: value})
    original_path = root / f"{original_key.digest()}.json"
    other_path = root / f"{other_key.digest()}.json"
    other_path.write_bytes(original_path.read_bytes())

    with pytest.raises(BindingMismatchError, match="key_mismatch"):
        registry.get(other_key)


def test_record_created_and_terminated_refuse_mismatched_identity(
    tmp_path: Path,
) -> None:
    registry = BindingRegistry(tmp_path / "bindings")
    key = _make_key()
    registry.reserve(
        key,
        image_digest=DIGEST_IMAGE,
        volume_id=key.volume_name(),
        labels_digest=LABELS_DIGEST,
        nonce=NONCE,
    )
    registry.record_created(key, container_id=CONTAINER_ID)

    with pytest.raises(BindingMismatchError, match="container_id_mismatch"):
        registry.record_created(key, container_id=OTHER_CONTAINER_ID)
    registry.record_running(
        key, container_id=CONTAINER_ID, started_at="2026-12-19T21:00:00Z"
    )
    with pytest.raises(BindingMismatchError, match="started_at_mismatch"):
        registry.record_terminated(
            key, _make_evidence(started_at="2026-12-19T22:00:00Z")
        )
    with pytest.raises(BindingMismatchError, match="container_id_mismatch"):
        registry.record_terminated(key, _make_evidence(container_id=OTHER_CONTAINER_ID))


def test_corrupt_and_symlink_records_are_refused(tmp_path: Path) -> None:
    root = tmp_path / "bindings"
    registry = BindingRegistry(root)
    key = _make_key()
    record_path = root / f"{key.digest()}.json"
    record_path.write_text("{truncated", encoding="utf-8")

    with pytest.raises(BindingCorruptError, match="invalid_json"):
        registry.get(key)

    record_path.write_text(json.dumps({"schema_version": 99}), encoding="utf-8")
    with pytest.raises(BindingCorruptError, match="invalid_record_keys"):
        registry.get(key)

    target = tmp_path / "outside.json"
    target.write_text("{}", encoding="utf-8")
    record_path.unlink()
    os.symlink(target, record_path)
    with pytest.raises(BindingCorruptError, match="symlink_refused"):
        registry.get(key)


def test_symlink_and_fifo_lock_files_are_refused(tmp_path: Path) -> None:
    root = tmp_path / "bindings"
    registry = BindingRegistry(root)
    key = _make_key()
    lock_path = root / f"{key.digest()}.lock"
    target = tmp_path / "outside.lock"
    target.write_text("", encoding="utf-8")
    os.symlink(target, lock_path)

    with pytest.raises(BindingCorruptError, match="symlink_refused"):
        registry.get(key)

    lock_path.unlink()
    os.mkfifo(lock_path)
    with pytest.raises(BindingCorruptError, match="non_regular_lock"):
        registry.get(key)


def test_find_by_attempt_filters_and_refuses_tampered_records(tmp_path: Path) -> None:
    root = tmp_path / "bindings"
    registry = BindingRegistry(root)
    target_key = _make_key(attempt_id="attempt-target", execution_domain_id="domain-1")
    other_attempt = _make_key(
        attempt_id="attempt-other", execution_domain_id="domain-1"
    )
    other_domain = _make_key(
        attempt_id="attempt-target", execution_domain_id="domain-2"
    )
    for key in (target_key, other_attempt, other_domain):
        registry.reserve(
            key,
            image_digest=DIGEST_IMAGE,
            volume_id=key.volume_name(),
            labels_digest=LABELS_DIGEST,
            nonce=NONCE,
        )

    matches = registry.find_by_attempt(
        attempt_id="attempt-target", execution_domain_id="domain-1"
    )

    assert [record.key for record in matches] == [target_key]

    bogus_path = root / "not-a-digest.json"
    bogus_path.write_text("{}", encoding="utf-8")
    with pytest.raises(BindingCorruptError, match="invalid_record_name"):
        registry.find_by_attempt(
            attempt_id="attempt-target", execution_domain_id="domain-1"
        )
    bogus_path.unlink()

    renamed_path = root / f"{'f' * 64}.json"
    renamed_path.write_bytes((root / f"{target_key.digest()}.json").read_bytes())
    with pytest.raises(BindingMismatchError, match="key_mismatch"):
        registry.find_by_attempt(
            attempt_id="attempt-target", execution_domain_id="domain-1"
        )
    renamed_path.unlink()

    outside = tmp_path / "outside-record.json"
    outside.write_text("{}", encoding="utf-8")
    symlink_path = root / f"{'e' * 64}.json"
    os.symlink(outside, symlink_path)
    with pytest.raises(BindingCorruptError, match="symlink_refused"):
        registry.find_by_attempt(
            attempt_id="attempt-target", execution_domain_id="domain-1"
        )


def test_reserve_enforce_unique_attempt_refuses_conflicting_key(tmp_path: Path) -> None:
    registry = BindingRegistry(tmp_path / "bindings")
    first = _make_key(incarnation_id="inc-1", lease_epoch=1)
    second = _make_key(incarnation_id="inc-2", lease_epoch=2)
    registry.reserve(
        first,
        image_digest=DIGEST_IMAGE,
        volume_id=first.volume_name(),
        labels_digest=LABELS_DIGEST,
        nonce=NONCE,
        enforce_unique_attempt=True,
    )

    with pytest.raises(BindingMismatchError, match="binding_mismatch"):
        registry.reserve(
            second,
            image_digest=DIGEST_IMAGE,
            volume_id=second.volume_name(),
            labels_digest=LABELS_DIGEST,
            nonce=NONCE,
            enforce_unique_attempt=True,
        )
