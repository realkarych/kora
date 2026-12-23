import os
import re
import stat
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from kora.plugins.runtime.docker.engine import (
    DockerEngine,
    EngineError,
    validate_container_id,
)
from kora.plugins.runtime.docker.registry import (
    BindingKey,
    BindingRecord,
    BindingRegistry,
    TerminationEvidence,
)
from kora.plugins.runtime.docker.spec import (
    JsonObject,
    SpecValidationError,
    compute_labels_digest,
    contains_forbidden_mount_path,
    validate_digest,
    validate_image_ref,
    validate_non_root_user,
)

DEFAULT_CGROUP_ROOT = Path("/sys/fs/cgroup")
_RFC3339_NANOS = re.compile(
    r"^(?P<head>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})"
    r"(?:\.(?P<frac>\d{1,9}))?(?P<tz>Z|[+-]\d{2}:\d{2})$"
)


def parse_rfc3339(value: str, *, code: str = "invalid_timestamp") -> datetime:
    """Parse a strict RFC3339 timestamp with up to 9 fractional digits into UTC."""
    match = _RFC3339_NANOS.fullmatch(value)
    if match is None:
        raise VerificationError(code)
    head = match.group("head")
    frac = match.group("frac")
    tz = match.group("tz")
    normalized_tz = "+00:00" if tz == "Z" else tz
    if frac is None:
        normalized = f"{head}{normalized_tz}"
    else:
        micros = frac[:6].ljust(6, "0")
        normalized = f"{head}.{micros}{normalized_tz}"
    try:
        return datetime.fromisoformat(normalized).astimezone(UTC)
    except (ValueError, OverflowError) as error:
        raise VerificationError(code) from error


class VerificationError(RuntimeError):
    """Structured error raised when container identity or exit checks fail."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"verification_error={code}")


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _as_mapping(value: object, code: str) -> JsonObject:
    if not isinstance(value, dict):
        raise VerificationError(code)
    return cast(JsonObject, value)


def _as_string_dict(value: object, code: str) -> dict[str, str]:
    mapping = _as_mapping(value, code)
    result: dict[str, str] = {}
    for key, item in mapping.items():
        if not isinstance(item, str):
            raise VerificationError(code)
        result[key] = item
    return result


def _extract_image_digest(raw_image: object) -> str:
    if not isinstance(raw_image, str):
        raise VerificationError("invalid_image_digest")
    try:
        return validate_digest(raw_image, "image")
    except SpecValidationError:
        pass
    try:
        _, digest = validate_image_ref(raw_image)
    except SpecValidationError as error:
        raise VerificationError("invalid_image_digest") from error
    return digest


def cgroup_paths(
    container_id: str, cgroup_root: Path = DEFAULT_CGROUP_ROOT
) -> tuple[Path, Path]:
    validated = validate_container_id(container_id)
    return (
        cgroup_root / "docker" / validated,
        cgroup_root / "system.slice" / f"docker-{validated}.scope",
    )


def cgroup_v2_absent(
    container_id: str, cgroup_root: Path = DEFAULT_CGROUP_ROOT
) -> bool:
    try:
        info = os.lstat(cgroup_root)
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return False
    for path in cgroup_paths(container_id, cgroup_root):
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        return False
    return True


def verify_container_identity(
    data: Mapping[str, object],
    *,
    expected_id: str,
    expected_name: str,
    expected_image_digest: str,
    expected_labels: Mapping[str, str],
    expected_labels_digest: str,
) -> str:
    """Verify full container ID, name, labels, labels digest, and image digest."""
    raw_id = data.get("Id")
    try:
        container_id = validate_container_id(raw_id)
    except EngineError as error:
        raise VerificationError("invalid_container_id") from error
    if container_id != expected_id:
        raise VerificationError("container_id_mismatch")
    if data.get("Name") != f"/{expected_name}":
        raise VerificationError("container_name_mismatch")
    if _extract_image_digest(data.get("Image")) != expected_image_digest:
        raise VerificationError("image_digest_mismatch")
    config = _as_mapping(data.get("Config"), "invalid_config")
    config_image = config.get("Image")
    if not isinstance(config_image, str):
        raise VerificationError("floating_image_ref")
    try:
        config_digest = _extract_image_digest(config_image)
    except VerificationError as error:
        raise VerificationError("floating_image_ref") from error
    if config_digest != expected_image_digest:
        raise VerificationError("image_digest_mismatch")
    actual_labels = _as_string_dict(config.get("Labels"), "invalid_labels")
    if actual_labels != dict(expected_labels):
        raise VerificationError("labels_mismatch")
    if compute_labels_digest(actual_labels) != expected_labels_digest:
        raise VerificationError("labels_digest_mismatch")
    return container_id


def verify_hardened_config(
    data: Mapping[str, object], *, expected_volume_id: str
) -> None:
    """Verify mandatory isolation, privilege, network, and mount invariants."""
    config = _as_mapping(data.get("Config"), "invalid_config")
    user = config.get("User")
    if not isinstance(user, str):
        raise VerificationError("invalid_user")
    try:
        validate_non_root_user(user)
    except SpecValidationError as error:
        raise VerificationError("invalid_user") from error
    host = _as_mapping(data.get("HostConfig"), "invalid_host_config")
    if host.get("NetworkMode") != "none":
        raise VerificationError("unsafe_network_mode")
    if host.get("PidMode") not in ("", "private"):
        raise VerificationError("unsafe_pid_mode")
    if host.get("IpcMode") != "private":
        raise VerificationError("unsafe_ipc_mode")
    if host.get("Privileged") is not False:
        raise VerificationError("privileged_container")
    if host.get("ReadonlyRootfs") is not True:
        raise VerificationError("writable_rootfs")
    if "CapAdd" not in host:
        raise VerificationError("extra_capabilities")
    cap_add = host["CapAdd"]
    if cap_add is not None and cap_add != []:
        raise VerificationError("extra_capabilities")
    if host.get("CapDrop") != ["ALL"]:
        raise VerificationError("missing_cap_drop")
    if host.get("SecurityOpt") != ["no-new-privileges:true"]:
        raise VerificationError("missing_no_new_privileges")
    restart = _as_mapping(host.get("RestartPolicy"), "invalid_restart_policy")
    if restart.get("Name") != "no":
        raise VerificationError("unsafe_restart_policy")
    pids_limit = host.get("PidsLimit")
    if not _is_strict_int(pids_limit) or cast(int, pids_limit) <= 0:
        raise VerificationError("missing_pids_limit")
    memory = host.get("Memory")
    if not _is_strict_int(memory) or cast(int, memory) <= 0:
        raise VerificationError("missing_memory_limit")
    if "Binds" not in host:
        raise VerificationError("forbidden_bind_mount")
    binds = host["Binds"]
    if binds is not None and binds != []:
        raise VerificationError("forbidden_bind_mount")
    host_mounts = host.get("Mounts")
    if host_mounts is not None:
        if not isinstance(host_mounts, list):
            raise VerificationError("unexpected_mounts")
        for item in cast(list[object], host_mounts):
            entry = _as_mapping(item, "unexpected_mounts")
            if (
                entry.get("Type") != "volume"
                or entry.get("Target") != "/work"
                or entry.get("Source") != expected_volume_id
                or contains_forbidden_mount_path(entry.get("Source"))
                or contains_forbidden_mount_path(entry.get("Target"))
            ):
                raise VerificationError("forbidden_mount_path")
    raw_mounts = data.get("Mounts")
    if not isinstance(raw_mounts, list) or len(cast(list[object], raw_mounts)) != 1:
        raise VerificationError("unexpected_mounts")
    mount = _as_mapping(cast(list[object], raw_mounts)[0], "unexpected_mounts")
    if (
        mount.get("Type") != "volume"
        or mount.get("Destination") != "/work"
        or mount.get("Driver") != "local"
        or mount.get("Name") != expected_volume_id
    ):
        raise VerificationError("unexpected_mounts")
    if contains_forbidden_mount_path(
        mount.get("Source")
    ) or contains_forbidden_mount_path(mount.get("Destination")):
        raise VerificationError("forbidden_mount_path")


def verify_interactive_config(
    data: Mapping[str, object],
    *,
    entrypoint: tuple[str, ...],
    user: str,
    pids_limit: int,
    memory_bytes: int,
) -> None:
    config = _as_mapping(data.get("Config"), "invalid_config")
    host = _as_mapping(data.get("HostConfig"), "invalid_host_config")
    log = _as_mapping(host.get("LogConfig"), "invalid_log_config")
    env = config.get("Env")
    if env is not None and (
        not isinstance(env, list)
        or any(
            not isinstance(item, str) or item.startswith("KORA_REQUEST_")
            for item in cast(list[object], env)
        )
    ):
        raise VerificationError("invalid_session_launch")
    if (
        host.get("PidsLimit") != pids_limit
        or host.get("Memory") != memory_bytes
        or config.get("Entrypoint") != list(entrypoint)
        or config.get("Cmd") not in ([], None)
        or config.get("User") != user
        or config.get("WorkingDir") != "/work"
        or config.get("Tty") is not False
        or config.get("OpenStdin") is not True
        or config.get("StdinOnce") is not True
        or config.get("AttachStdin") is not True
        or config.get("AttachStdout") is not True
        or config.get("AttachStderr") is not True
        or config.get("Healthcheck") is not None
        or log.get("Type") != "none"
    ):
        raise VerificationError("invalid_session_launch")


def resolve_ambiguous_create(
    engine: DockerEngine,
    record: BindingRecord,
    expected_labels: Mapping[str, str],
) -> str | None:
    """Resolve an ambiguous create by name and labels; fail closed on drift."""
    if not expected_labels:
        raise VerificationError("invalid_labels")
    if compute_labels_digest(expected_labels) != record.labels_digest:
        raise VerificationError("labels_digest_mismatch")
    by_name = engine.inspect_container(record.container_name)
    by_labels = engine.list_containers_by_labels(expected_labels, include_stopped=True)
    if len(by_labels) > 1:
        raise VerificationError("multiple_matching_containers")
    if by_name is None:
        if by_labels:
            raise VerificationError("container_name_mismatch")
        return None
    raw_id = by_name.get("Id")
    try:
        container_id = validate_container_id(raw_id)
    except EngineError as error:
        raise VerificationError("invalid_container_id") from error
    if record.container_id is not None and container_id != record.container_id:
        raise VerificationError("container_id_mismatch")
    if by_labels and by_labels[0].get("Id") != container_id:
        raise VerificationError("ambiguous_identity")
    verify_container_identity(
        by_name,
        expected_id=container_id,
        expected_name=record.container_name,
        expected_image_digest=record.image_digest,
        expected_labels=expected_labels,
        expected_labels_digest=record.labels_digest,
    )
    verify_hardened_config(by_name, expected_volume_id=record.volume_id)
    return container_id


def verify_termination(
    data: Mapping[str, object],
    record: BindingRecord,
    expected_labels: Mapping[str, str],
    *,
    cgroup_root: Path = DEFAULT_CGROUP_ROOT,
    verified_at: str | None = None,
) -> TerminationEvidence:
    """Verify whole-container termination and cgroup v2 absence, recording OOMKilled."""
    if record.container_id is None:
        raise VerificationError("missing_container_id")
    if record.started_at is None:
        raise VerificationError("missing_started_at")
    container_id = verify_container_identity(
        data,
        expected_id=record.container_id,
        expected_name=record.container_name,
        expected_image_digest=record.image_digest,
        expected_labels=expected_labels,
        expected_labels_digest=record.labels_digest,
    )
    restart_count = data.get("RestartCount")
    if not _is_strict_int(restart_count) or restart_count != 0:
        raise VerificationError("container_restarted")
    state = _as_mapping(data.get("State"), "invalid_state")
    started_at = state.get("StartedAt")
    if not isinstance(started_at, str) or started_at != record.started_at:
        raise VerificationError("started_at_changed")
    parse_rfc3339(started_at, code="invalid_started_at")
    if state.get("Status") != "exited":
        raise VerificationError("container_not_exited")
    pid = state.get("Pid")
    if not _is_strict_int(pid) or pid != 0:
        raise VerificationError("container_pid_active")
    exit_code = state.get("ExitCode")
    if not _is_strict_int(exit_code):
        raise VerificationError("invalid_exit_code")
    oom_killed = state.get("OOMKilled")
    if not isinstance(oom_killed, bool):
        raise VerificationError("invalid_oom_killed")
    finished_at = state.get("FinishedAt")
    if (
        not isinstance(finished_at, str)
        or not finished_at
        or finished_at == "0001-01-01T00:00:00Z"
    ):
        raise VerificationError("invalid_finished_at")
    parse_rfc3339(finished_at, code="invalid_finished_at")
    if not cgroup_v2_absent(container_id, cgroup_root):
        raise VerificationError("cgroup_still_present")
    timestamp = (
        verified_at
        if verified_at is not None
        else datetime.now(UTC).isoformat().replace("+00:00", "Z")
    )
    parse_rfc3339(timestamp, code="invalid_verified_at")
    return TerminationEvidence(
        container_id=container_id,
        started_at=started_at,
        finished_at=finished_at,
        exit_code=cast(int, exit_code),
        oom_killed=oom_killed,
        restart_count=0,
        cgroup_absent=True,
        image_digest=record.image_digest,
        labels_digest=record.labels_digest,
        verified_at=timestamp,
    )


def cleanup_verified_container(
    engine: DockerEngine,
    registry: BindingRegistry,
    key: BindingKey,
) -> BindingRecord:
    """Delete container and volume after durable termination evidence exists."""
    record = registry.require_cleanup_allowed(key)
    if record.container_id is None:
        raise VerificationError("missing_container_id")
    engine.remove_container_and_volume(record.container_id, record.volume_id)
    return registry.record_cleaned(key)
