import errno
import fcntl
import hashlib
import json
import os
import secrets
import stat
import sys
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import cast

from kora.plugins.runtime.docker.spec import (
    JsonObject,
    SpecValidationError,
    validate_digest,
    validate_hex_64,
    validate_label_token,
    validate_nonce,
    validate_role,
)

SCHEMA_VERSION = 1
MAX_RECORD_BYTES = 65_536
MAX_REGISTRY_ENTRIES = 4_096
_F_FULLFSYNC = 51


class RegistryError(RuntimeError):
    """Structured error raised by the durable host binding registry."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"registry_error={code}")


class BindingMismatchError(RegistryError):
    """Raised when recovered or updated binding identity does not match."""

    def __init__(self, code: str = "binding_mismatch") -> None:
        super().__init__(code)


class BindingCorruptError(RegistryError):
    """Raised when a persisted binding record is malformed or tampered with."""

    def __init__(self, code: str = "binding_corrupt") -> None:
        super().__init__(code)


class CleanupRefusedError(RegistryError):
    """Raised when cleanup is attempted before durable termination evidence exists."""

    def __init__(self, code: str = "cleanup_refused") -> None:
        super().__init__(code)


class BindingState(StrEnum):
    """Lifecycle states persisted for a host container binding."""

    CREATING = "creating"
    CREATED = "created"
    RUNNING = "running"
    TERMINATED = "terminated"
    CLEANED = "cleaned"


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_non_empty_string(value: str, field_name: str) -> str:
    if not value or "\x00" in value or len(value) > 256:
        raise SpecValidationError(f"{field_name} must be a bounded non-empty string")
    return value


@dataclass(frozen=True)
class BindingKey:
    """Unique host-side authority key for a Docker worker attempt binding."""

    attempt_id: str
    execution_domain_id: str
    worker_id: str
    incarnation_id: str
    lease_epoch: int
    dispatcher_id: str
    request_digest: str

    def __post_init__(self) -> None:
        _validate_non_empty_string(self.attempt_id, "attempt_id")
        _validate_non_empty_string(self.execution_domain_id, "execution_domain_id")
        _validate_non_empty_string(self.worker_id, "worker_id")
        _validate_non_empty_string(self.incarnation_id, "incarnation_id")
        if not _is_strict_int(self.lease_epoch) or self.lease_epoch < 0:
            raise SpecValidationError("lease_epoch must be a non-negative integer")
        _validate_non_empty_string(self.dispatcher_id, "dispatcher_id")
        validate_digest(self.request_digest, "request_digest")

    def to_dict(self) -> dict[str, str | int]:
        return {
            "attempt_id": self.attempt_id,
            "execution_domain_id": self.execution_domain_id,
            "worker_id": self.worker_id,
            "incarnation_id": self.incarnation_id,
            "lease_epoch": self.lease_epoch,
            "dispatcher_id": self.dispatcher_id,
            "request_digest": self.request_digest,
        }

    def digest(self) -> str:
        canonical = json.dumps(
            self.to_dict(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def container_name(self) -> str:
        return f"kora-cand-{self.digest()[:32]}"

    def volume_name(self) -> str:
        return f"kora-work-{self.digest()[:32]}"


@dataclass(frozen=True)
class TerminationEvidence:
    """Verified whole-container termination evidence stored before cleanup."""

    container_id: str
    started_at: str
    finished_at: str
    exit_code: int
    oom_killed: bool
    restart_count: int
    cgroup_absent: bool
    image_digest: str
    labels_digest: str
    verified_at: str

    def __post_init__(self) -> None:
        validate_hex_64(self.container_id, "container_id")
        _validate_non_empty_string(self.started_at, "started_at")
        _validate_non_empty_string(self.finished_at, "finished_at")
        if not _is_strict_int(self.exit_code):
            raise SpecValidationError("exit_code must be an integer")
        if type(self.oom_killed) is not bool:
            raise SpecValidationError("oom_killed must be a boolean")
        if not _is_strict_int(self.restart_count) or self.restart_count != 0:
            raise SpecValidationError("restart_count must be zero")
        if self.cgroup_absent is not True:
            raise SpecValidationError("cgroup_absent must be true")
        validate_digest(self.image_digest, "image_digest")
        validate_hex_64(self.labels_digest, "labels_digest")
        _validate_non_empty_string(self.verified_at, "verified_at")

    def to_dict(self) -> dict[str, str | int | bool]:
        return {
            "container_id": self.container_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "exit_code": self.exit_code,
            "oom_killed": self.oom_killed,
            "restart_count": self.restart_count,
            "cgroup_absent": self.cgroup_absent,
            "image_digest": self.image_digest,
            "labels_digest": self.labels_digest,
            "verified_at": self.verified_at,
        }


@dataclass(frozen=True)
class BindingRecord:
    """Persisted host binding linking an authority key to Engine resources."""

    key: BindingKey
    container_id: str | None
    container_name: str
    image_digest: str
    volume_id: str
    started_at: str | None
    labels_digest: str
    nonce: str
    role: str
    state: BindingState
    termination: TerminationEvidence | None = None

    def __post_init__(self) -> None:
        if self.container_name != self.key.container_name():
            raise BindingMismatchError("container_name_mismatch")
        validate_digest(self.image_digest, "image_digest")
        validate_label_token(self.volume_id, "volume_id")
        validate_hex_64(self.labels_digest, "labels_digest")
        validate_nonce(self.nonce)
        validate_role(self.role)
        if self.container_id is not None:
            validate_hex_64(self.container_id, "container_id")
        if self.started_at is not None:
            _validate_non_empty_string(self.started_at, "started_at")
        if (
            self.state
            in {
                BindingState.CREATED,
                BindingState.RUNNING,
                BindingState.TERMINATED,
                BindingState.CLEANED,
            }
            and self.container_id is None
        ):
            raise BindingCorruptError("missing_container_id")
        if (
            self.state
            in {
                BindingState.RUNNING,
                BindingState.TERMINATED,
                BindingState.CLEANED,
            }
            and self.started_at is None
        ):
            raise BindingCorruptError("missing_started_at")
        if self.state in {BindingState.TERMINATED, BindingState.CLEANED}:
            if self.termination is None:
                raise BindingCorruptError("missing_termination_evidence")
            if (
                self.termination.container_id != self.container_id
                or self.termination.started_at != self.started_at
                or self.termination.image_digest != self.image_digest
                or self.termination.labels_digest != self.labels_digest
            ):
                raise BindingMismatchError("termination_evidence_mismatch")
        elif self.termination is not None:
            raise BindingCorruptError("unexpected_termination_evidence")

    def to_dict(self) -> JsonObject:
        return {
            "schema_version": SCHEMA_VERSION,
            "key": self.key.to_dict(),
            "container_id": self.container_id,
            "container_name": self.container_name,
            "image_digest": self.image_digest,
            "volume_id": self.volume_id,
            "started_at": self.started_at,
            "labels_digest": self.labels_digest,
            "nonce": self.nonce,
            "role": self.role,
            "state": self.state.value,
            "termination": (
                None if self.termination is None else self.termination.to_dict()
            ),
        }


def _require_mapping(value: object, expected_keys: frozenset[str]) -> JsonObject:
    if not isinstance(value, dict):
        raise BindingCorruptError("invalid_record_shape")
    mapping = cast(JsonObject, value)
    if frozenset(mapping.keys()) != expected_keys:
        raise BindingCorruptError("invalid_record_keys")
    return mapping


def _require_str(mapping: Mapping[str, object], key: str) -> str:
    value = mapping[key]
    if not isinstance(value, str):
        raise BindingCorruptError("invalid_field_type")
    return value


def _require_optional_str(mapping: Mapping[str, object], key: str) -> str | None:
    value = mapping[key]
    if value is None:
        return None
    if not isinstance(value, str):
        raise BindingCorruptError("invalid_field_type")
    return value


def _require_int(mapping: Mapping[str, object], key: str) -> int:
    value = mapping[key]
    if not _is_strict_int(value):
        raise BindingCorruptError("invalid_field_type")
    return cast(int, value)


def _require_bool(mapping: Mapping[str, object], key: str) -> bool:
    value = mapping[key]
    if not isinstance(value, bool):
        raise BindingCorruptError("invalid_field_type")
    return value


_KEY_FIELDS = frozenset(
    {
        "attempt_id",
        "execution_domain_id",
        "worker_id",
        "incarnation_id",
        "lease_epoch",
        "dispatcher_id",
        "request_digest",
    }
)
_TERMINATION_FIELDS = frozenset(
    {
        "container_id",
        "started_at",
        "finished_at",
        "exit_code",
        "oom_killed",
        "restart_count",
        "cgroup_absent",
        "image_digest",
        "labels_digest",
        "verified_at",
    }
)
_RECORD_FIELDS = frozenset(
    {
        "schema_version",
        "key",
        "container_id",
        "container_name",
        "image_digest",
        "volume_id",
        "started_at",
        "labels_digest",
        "nonce",
        "role",
        "state",
        "termination",
    }
)


def _parse_record(payload: bytes) -> BindingRecord:
    try:
        decoded: object = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BindingCorruptError("invalid_json") from error
    root = _require_mapping(decoded, _RECORD_FIELDS)
    if root["schema_version"] != SCHEMA_VERSION or isinstance(
        root["schema_version"], bool
    ):
        raise BindingCorruptError("unsupported_schema_version")
    raw_key = _require_mapping(root["key"], _KEY_FIELDS)
    try:
        key = BindingKey(
            attempt_id=_require_str(raw_key, "attempt_id"),
            execution_domain_id=_require_str(raw_key, "execution_domain_id"),
            worker_id=_require_str(raw_key, "worker_id"),
            incarnation_id=_require_str(raw_key, "incarnation_id"),
            lease_epoch=_require_int(raw_key, "lease_epoch"),
            dispatcher_id=_require_str(raw_key, "dispatcher_id"),
            request_digest=_require_str(raw_key, "request_digest"),
        )
        raw_state = _require_str(root, "state")
        state = BindingState(raw_state)
        raw_termination = root["termination"]
        termination: TerminationEvidence | None = None
        if raw_termination is not None:
            term_map = _require_mapping(raw_termination, _TERMINATION_FIELDS)
            termination = TerminationEvidence(
                container_id=_require_str(term_map, "container_id"),
                started_at=_require_str(term_map, "started_at"),
                finished_at=_require_str(term_map, "finished_at"),
                exit_code=_require_int(term_map, "exit_code"),
                oom_killed=_require_bool(term_map, "oom_killed"),
                restart_count=_require_int(term_map, "restart_count"),
                cgroup_absent=_require_bool(term_map, "cgroup_absent"),
                image_digest=_require_str(term_map, "image_digest"),
                labels_digest=_require_str(term_map, "labels_digest"),
                verified_at=_require_str(term_map, "verified_at"),
            )
        return BindingRecord(
            key=key,
            container_id=_require_optional_str(root, "container_id"),
            container_name=_require_str(root, "container_name"),
            image_digest=_require_str(root, "image_digest"),
            volume_id=_require_str(root, "volume_id"),
            started_at=_require_optional_str(root, "started_at"),
            labels_digest=_require_str(root, "labels_digest"),
            nonce=_require_str(root, "nonce"),
            role=_require_str(root, "role"),
            state=state,
            termination=termination,
        )
    except (SpecValidationError, ValueError) as error:
        raise BindingCorruptError("invalid_record_values") from error


def _synchronize(descriptor: int) -> None:
    if sys.platform == "darwin":
        fcntl.fcntl(descriptor, _F_FULLFSYNC)
    else:
        os.fsync(descriptor)


def _open_directory(root: Path) -> int:
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(root, flags)
    except OSError as error:
        raise BindingCorruptError("invalid_registry_root") from error
    mode = os.fstat(descriptor).st_mode
    if not stat.S_ISDIR(mode):
        os.close(descriptor)
        raise BindingCorruptError("invalid_registry_root")
    return descriptor


def _unlink_if_present(dir_fd: int, name: str) -> None:
    try:
        os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return


def _write_atomic(dir_fd: int, name: str, encoded: bytes) -> None:
    temporary = f"{name}.tmp-{secrets.token_hex(8)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(temporary, flags, 0o600, dir_fd=dir_fd)
    try:
        try:
            view = memoryview(encoded)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise OSError(errno.EIO, "short write")
                view = view[written:]
            _synchronize(descriptor)
        finally:
            os.close(descriptor)
        os.replace(temporary, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        _unlink_if_present(dir_fd, temporary)
        raise
    _synchronize(dir_fd)


def _read_file(dir_fd: int, name: str) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(name, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise BindingCorruptError("symlink_refused") from error
        raise
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise BindingCorruptError("non_regular_record")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(descriptor, MAX_RECORD_BYTES - total + 1)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_RECORD_BYTES:
                raise BindingCorruptError("oversized_record")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _attempt_lock_name(execution_domain_id: str, attempt_id: str) -> str:
    canonical = json.dumps(
        {"attempt_id": attempt_id, "execution_domain_id": execution_domain_id},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return f"attempt-{hashlib.sha256(canonical).hexdigest()}.lock"


class BindingRegistry:
    """Durable fsync'd host-side registry for Docker worker container bindings."""

    def __init__(self, root: Path) -> None:
        self.root = root
        fd = _open_directory(self.root)
        os.close(fd)

    @contextmanager
    def _open_flock(self, dir_fd: int, lock_name: str) -> Generator[None, None, None]:
        lock_fd: int | None = None
        lock_flags = (
            os.O_RDWR
            | os.O_CREAT
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        try:
            for attempt in range(4):
                try:
                    lock_fd = os.open(lock_name, lock_flags, 0o600, dir_fd=dir_fd)
                    break
                except FileNotFoundError:
                    if attempt == 3:
                        raise
                except OSError as error:
                    if error.errno == errno.ELOOP:
                        raise BindingCorruptError("symlink_refused") from None
                    raise
            if lock_fd is None:
                raise BindingCorruptError("invalid_lock")
            info = os.fstat(lock_fd)
            if not stat.S_ISREG(info.st_mode):
                raise BindingCorruptError("non_regular_lock")
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            yield
        finally:
            if lock_fd is not None:
                os.close(lock_fd)

    @contextmanager
    def _locked_attempt(
        self, execution_domain_id: str, attempt_id: str
    ) -> Generator[None, None, None]:
        dir_fd = _open_directory(self.root)
        try:
            lock_name = _attempt_lock_name(execution_domain_id, attempt_id)
            with self._open_flock(dir_fd, lock_name):
                yield
        finally:
            os.close(dir_fd)

    @contextmanager
    def _locked_digest(self, digest: str) -> Generator[tuple[int, str], None, None]:
        dir_fd = _open_directory(self.root)
        try:
            with self._open_flock(dir_fd, f"{digest}.lock"):
                yield dir_fd, f"{digest}.json"
        finally:
            os.close(dir_fd)

    @contextmanager
    def _locked_binding(
        self, key: BindingKey
    ) -> Generator[tuple[int, str], None, None]:
        with self._locked_digest(key.digest()) as locked:
            yield locked

    def _read_locked(
        self, dir_fd: int, record_name: str, key: BindingKey
    ) -> BindingRecord | None:
        payload = _read_file(dir_fd, record_name)
        if payload is None:
            return None
        record = _parse_record(payload)
        if record.key != key:
            raise BindingMismatchError("key_mismatch")
        return record

    def _write_locked(
        self, dir_fd: int, record_name: str, record: BindingRecord
    ) -> None:
        encoded = json.dumps(
            record.to_dict(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        if len(encoded) > MAX_RECORD_BYTES:
            raise BindingCorruptError("oversized_record")
        _write_atomic(dir_fd, record_name, encoded)

    def get(self, key: BindingKey) -> BindingRecord | None:
        with self._locked_binding(key) as (dir_fd, record_name):
            return self._read_locked(dir_fd, record_name, key)

    def find_by_attempt(
        self, *, attempt_id: str, execution_domain_id: str
    ) -> list[BindingRecord]:
        """Return persisted bindings matching domain and attempt under file locks."""
        _validate_non_empty_string(attempt_id, "attempt_id")
        _validate_non_empty_string(execution_domain_id, "execution_domain_id")
        dir_fd = _open_directory(self.root)
        try:
            entries = sorted(os.listdir(dir_fd))
        finally:
            os.close(dir_fd)
        if len(entries) > MAX_REGISTRY_ENTRIES:
            raise BindingCorruptError("registry_too_large")
        matches: list[BindingRecord] = []
        for entry in entries:
            if not entry.endswith(".json"):
                continue
            stem = entry.removesuffix(".json")
            try:
                validate_hex_64(stem, "record_digest")
            except SpecValidationError as error:
                raise BindingCorruptError("invalid_record_name") from error
            with self._locked_digest(stem) as (scan_fd, record_name):
                payload = _read_file(scan_fd, record_name)
                if payload is None:
                    continue
                record = _parse_record(payload)
                if record.key.digest() != stem:
                    raise BindingMismatchError("key_mismatch")
                if (
                    record.key.attempt_id == attempt_id
                    and record.key.execution_domain_id == execution_domain_id
                ):
                    matches.append(record)
        return matches

    def reserve(
        self,
        key: BindingKey,
        *,
        image_digest: str,
        volume_id: str,
        labels_digest: str,
        nonce: str,
        role: str = "candidate",
        enforce_unique_attempt: bool = False,
    ) -> BindingRecord:
        def _reserve_locked() -> BindingRecord:
            if enforce_unique_attempt:
                existing_matches = self.find_by_attempt(
                    attempt_id=key.attempt_id,
                    execution_domain_id=key.execution_domain_id,
                )
                for match in existing_matches:
                    if match.key != key:
                        raise BindingMismatchError("binding_mismatch")
            with self._locked_binding(key) as (dir_fd, record_name):
                existing = self._read_locked(dir_fd, record_name, key)
                if existing is not None:
                    if (
                        existing.image_digest != image_digest
                        or existing.volume_id != volume_id
                        or existing.labels_digest != labels_digest
                        or existing.nonce != nonce
                        or existing.role != role
                    ):
                        raise BindingMismatchError("existing_binding_differs")
                    return existing
                record = BindingRecord(
                    key=key,
                    container_id=None,
                    container_name=key.container_name(),
                    image_digest=image_digest,
                    volume_id=volume_id,
                    started_at=None,
                    labels_digest=labels_digest,
                    nonce=nonce,
                    role=role,
                    state=BindingState.CREATING,
                    termination=None,
                )
                self._write_locked(dir_fd, record_name, record)
                return record

        if enforce_unique_attempt:
            with self._locked_attempt(key.execution_domain_id, key.attempt_id):
                return _reserve_locked()
        return _reserve_locked()

    def record_created(
        self,
        key: BindingKey,
        *,
        container_id: str,
        volume_id: str | None = None,
    ) -> BindingRecord:
        validate_hex_64(container_id, "container_id")
        with self._locked_binding(key) as (dir_fd, record_name):
            existing = self._read_locked(dir_fd, record_name, key)
            if existing is None:
                raise BindingMismatchError("binding_not_found")
            if volume_id is not None and volume_id != existing.volume_id:
                raise BindingMismatchError("volume_id_mismatch")
            if existing.container_id is not None:
                if existing.container_id != container_id:
                    raise BindingMismatchError("container_id_mismatch")
                return existing
            if existing.state != BindingState.CREATING:
                raise BindingMismatchError("invalid_state_transition")
            updated = BindingRecord(
                key=existing.key,
                container_id=container_id,
                container_name=existing.container_name,
                image_digest=existing.image_digest,
                volume_id=existing.volume_id,
                started_at=None,
                labels_digest=existing.labels_digest,
                nonce=existing.nonce,
                role=existing.role,
                state=BindingState.CREATED,
                termination=None,
            )
            self._write_locked(dir_fd, record_name, updated)
            return updated

    def record_running(
        self,
        key: BindingKey,
        *,
        container_id: str,
        started_at: str,
    ) -> BindingRecord:
        validate_hex_64(container_id, "container_id")
        _validate_non_empty_string(started_at, "started_at")
        with self._locked_binding(key) as (dir_fd, record_name):
            existing = self._read_locked(dir_fd, record_name, key)
            if existing is None:
                raise BindingMismatchError("binding_not_found")
            if existing.container_id != container_id:
                raise BindingMismatchError("container_id_mismatch")
            if existing.state == BindingState.RUNNING:
                if existing.started_at != started_at:
                    raise BindingMismatchError("started_at_mismatch")
                return existing
            if existing.state != BindingState.CREATED:
                raise BindingMismatchError("invalid_state_transition")
            updated = BindingRecord(
                key=existing.key,
                container_id=existing.container_id,
                container_name=existing.container_name,
                image_digest=existing.image_digest,
                volume_id=existing.volume_id,
                started_at=started_at,
                labels_digest=existing.labels_digest,
                nonce=existing.nonce,
                role=existing.role,
                state=BindingState.RUNNING,
                termination=None,
            )
            self._write_locked(dir_fd, record_name, updated)
            return updated

    def record_terminated(
        self,
        key: BindingKey,
        evidence: TerminationEvidence,
    ) -> BindingRecord:
        with self._locked_binding(key) as (dir_fd, record_name):
            existing = self._read_locked(dir_fd, record_name, key)
            if existing is None:
                raise BindingMismatchError("binding_not_found")
            if existing.container_id != evidence.container_id:
                raise BindingMismatchError("container_id_mismatch")
            if existing.image_digest != evidence.image_digest:
                raise BindingMismatchError("image_digest_mismatch")
            if existing.labels_digest != evidence.labels_digest:
                raise BindingMismatchError("labels_digest_mismatch")
            if existing.started_at is not None and (
                existing.started_at != evidence.started_at
            ):
                raise BindingMismatchError("started_at_mismatch")
            if existing.state in {BindingState.TERMINATED, BindingState.CLEANED}:
                if existing.termination != evidence:
                    raise BindingMismatchError("termination_evidence_mismatch")
                return existing
            if existing.state not in {BindingState.CREATED, BindingState.RUNNING}:
                raise BindingMismatchError("invalid_state_transition")
            updated = BindingRecord(
                key=existing.key,
                container_id=existing.container_id,
                container_name=existing.container_name,
                image_digest=existing.image_digest,
                volume_id=existing.volume_id,
                started_at=evidence.started_at,
                labels_digest=existing.labels_digest,
                nonce=existing.nonce,
                role=existing.role,
                state=BindingState.TERMINATED,
                termination=evidence,
            )
            self._write_locked(dir_fd, record_name, updated)
            return updated

    def require_cleanup_allowed(self, key: BindingKey) -> BindingRecord:
        with self._locked_binding(key) as (dir_fd, record_name):
            existing = self._read_locked(dir_fd, record_name, key)
            if existing is None:
                raise CleanupRefusedError("binding_not_found")
            if existing.state not in {BindingState.TERMINATED, BindingState.CLEANED}:
                raise CleanupRefusedError("termination_not_recorded")
            if existing.termination is None:
                raise CleanupRefusedError("termination_not_recorded")
            return existing

    def record_cleaned(self, key: BindingKey) -> BindingRecord:
        with self._locked_binding(key) as (dir_fd, record_name):
            existing = self._read_locked(dir_fd, record_name, key)
            if existing is None:
                raise CleanupRefusedError("binding_not_found")
            if existing.state == BindingState.CLEANED:
                return existing
            if (
                existing.state != BindingState.TERMINATED
                or existing.termination is None
            ):
                raise CleanupRefusedError("termination_not_recorded")
            updated = BindingRecord(
                key=existing.key,
                container_id=existing.container_id,
                container_name=existing.container_name,
                image_digest=existing.image_digest,
                volume_id=existing.volume_id,
                started_at=existing.started_at,
                labels_digest=existing.labels_digest,
                nonce=existing.nonce,
                role=existing.role,
                state=BindingState.CLEANED,
                termination=existing.termination,
            )
            self._write_locked(dir_fd, record_name, updated)
            return updated
