import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass

LABEL_DOMAIN = "kora.worker.domain"
LABEL_ATTEMPT = "kora.worker.attempt"
LABEL_REQUEST_DIGEST = "kora.worker.request_digest"
LABEL_NONCE = "kora.worker.nonce"
LABEL_ROLE = "kora.worker.role"

MIN_MEMORY_BYTES = 6 * 1024 * 1024
MAX_MEMORY_BYTES = 512 * 1024 * 1024 * 1024
MAX_PIDS_LIMIT = 4096
MAX_LABEL_LENGTH = 128

_DIGEST_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")
_HEX_64_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_NONCE_PATTERN = re.compile(r"^[0-9a-f]{16,64}$")
_LABEL_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_ROLE_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_USER_PATTERN = re.compile(r"^[1-9][0-9]*:[1-9][0-9]*$")
_ENV_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_IMAGE_REF_PATTERN = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::[0-9]+)?/)?"
    r"[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*"
    r"@(?P<digest>sha256:[0-9a-f]{64})$"
)
_FORBIDDEN_MOUNT_SUBSTRINGS = (
    "docker.sock",
    "/var/run/docker",
    "/run/docker",
)

JsonObject = dict[str, object]


class SpecValidationError(ValueError):
    """Raised when a container specification or identity input violates invariants."""


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_digest(value: str, field_name: str = "digest") -> str:
    if not _DIGEST_PATTERN.fullmatch(value):
        raise SpecValidationError(f"{field_name} must be a sha256:<64-hex> digest")
    return value


def validate_hex_64(value: str, field_name: str = "id") -> str:
    if not _HEX_64_PATTERN.fullmatch(value):
        raise SpecValidationError(f"{field_name} must be 64 lowercase hex characters")
    return value


def validate_image_ref(image: str) -> tuple[str, str]:
    match = _IMAGE_REF_PATTERN.fullmatch(image)
    if match is None:
        raise SpecValidationError(
            "image must be an immutable repository@sha256:<64-hex> reference"
        )
    return image, match.group("digest")


def validate_label_token(value: str, field_name: str) -> str:
    if len(value) > MAX_LABEL_LENGTH or not _LABEL_TOKEN_PATTERN.fullmatch(value):
        raise SpecValidationError(f"{field_name} is not a valid label token")
    return value


def validate_nonce(value: str) -> str:
    if not _NONCE_PATTERN.fullmatch(value):
        raise SpecValidationError("nonce must be 16 to 64 lowercase hex characters")
    return value


def validate_role(value: str) -> str:
    if not _ROLE_PATTERN.fullmatch(value):
        raise SpecValidationError("role must be a lowercase identifier")
    return value


def validate_non_root_user(value: str) -> str:
    if not _USER_PATTERN.fullmatch(value):
        raise SpecValidationError("user must be a non-root numeric uid:gid pair")
    return value


def compute_labels_digest(labels: Mapping[str, str]) -> str:
    canonical = json.dumps(
        dict(labels),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def build_labels(
    *,
    domain: str,
    attempt: str,
    request_digest: str,
    nonce: str,
    role: str = "candidate",
) -> dict[str, str]:
    return {
        LABEL_DOMAIN: validate_label_token(domain, "domain"),
        LABEL_ATTEMPT: validate_label_token(attempt, "attempt"),
        LABEL_REQUEST_DIGEST: validate_digest(request_digest, "request_digest"),
        LABEL_NONCE: validate_nonce(nonce),
        LABEL_ROLE: validate_role(role),
    }


def _validate_env(env: tuple[str, ...]) -> list[str]:
    result: list[str] = []
    for entry in env:
        if "=" not in entry or "\x00" in entry or "\n" in entry or "\r" in entry:
            raise SpecValidationError("environment entries must be single-line KEY=VAL")
        name, _ = entry.split("=", 1)
        if not _ENV_NAME_PATTERN.fullmatch(name):
            raise SpecValidationError("environment variable name is invalid")
        result.append(entry)
    return result


def _validate_command(values: tuple[str, ...], field_name: str) -> list[str]:
    if field_name == "entrypoint" and (not values or not values[0]):
        raise SpecValidationError("entrypoint must contain a non-empty executable")
    for item in values:
        if "\x00" in item:
            raise SpecValidationError(f"{field_name} must not contain NUL bytes")
    return list(values)


def _check_mount_forbidden(value: object) -> bool:
    if not isinstance(value, str):
        return False
    lowered = value.lower()
    return any(marker in lowered for marker in _FORBIDDEN_MOUNT_SUBSTRINGS)


@dataclass(frozen=True)
class CandidateSpec:
    """Validated hardened candidate container specification for Engine API 1.45."""

    image: str
    container_name: str
    volume_name: str
    domain: str
    attempt: str
    request_digest: str
    nonce: str
    entrypoint: tuple[str, ...]
    user: str
    pids_limit: int
    memory_bytes: int
    role: str = "candidate"
    cmd: tuple[str, ...] = ()
    env: tuple[str, ...] = ()
    attach_stdio: bool = False

    def __post_init__(self) -> None:
        validate_image_ref(self.image)
        validate_label_token(self.container_name, "container_name")
        validate_label_token(self.volume_name, "volume_name")
        build_labels(
            domain=self.domain,
            attempt=self.attempt,
            request_digest=self.request_digest,
            nonce=self.nonce,
            role=self.role,
        )
        _validate_command(self.entrypoint, "entrypoint")
        _validate_command(self.cmd, "cmd")
        _validate_env(self.env)
        validate_non_root_user(self.user)
        if not _is_strict_int(self.pids_limit) or not (
            1 <= self.pids_limit <= MAX_PIDS_LIMIT
        ):
            raise SpecValidationError("pids_limit must be between 1 and 4096")
        if not _is_strict_int(self.memory_bytes) or not (
            MIN_MEMORY_BYTES <= self.memory_bytes <= MAX_MEMORY_BYTES
        ):
            raise SpecValidationError("memory_bytes is outside allowed bounds")

    @property
    def image_digest(self) -> str:
        _, digest = validate_image_ref(self.image)
        return digest

    @property
    def labels(self) -> dict[str, str]:
        return build_labels(
            domain=self.domain,
            attempt=self.attempt,
            request_digest=self.request_digest,
            nonce=self.nonce,
            role=self.role,
        )

    @property
    def labels_digest(self) -> str:
        return compute_labels_digest(self.labels)

    def to_engine_payload(self) -> JsonObject:
        payload: JsonObject = {
            "Image": self.image,
            "User": self.user,
            "Entrypoint": list(self.entrypoint),
            "WorkingDir": "/work",
            "Labels": self.labels,
            "Volumes": {"/work": {}},
            "HostConfig": {
                "NetworkMode": "none",
                "PidMode": "",
                "IpcMode": "private",
                "Privileged": False,
                "ReadonlyRootfs": True,
                "CapDrop": ["ALL"],
                "CapAdd": [],
                "SecurityOpt": ["no-new-privileges:true"],
                "RestartPolicy": {"Name": "no"},
                "LogConfig": {"Type": "none"},
                "PidsLimit": self.pids_limit,
                "Memory": self.memory_bytes,
                "Binds": [],
                "Mounts": [
                    {
                        "Type": "volume",
                        "Source": self.volume_name,
                        "Target": "/work",
                        "ReadOnly": False,
                    }
                ],
            },
        }
        if self.attach_stdio:
            payload.update(
                AttachStdin=True,
                AttachStdout=True,
                AttachStderr=True,
                OpenStdin=True,
                StdinOnce=True,
                Tty=False,
            )
        if self.cmd:
            payload["Cmd"] = list(self.cmd)
        if self.env:
            payload["Env"] = list(self.env)
        return payload


def contains_forbidden_mount_path(path: object) -> bool:
    return _check_mount_forbidden(path)
