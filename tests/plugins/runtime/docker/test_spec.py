from typing import cast

import pytest

from kora.plugins.runtime.docker import (
    LABEL_ATTEMPT,
    LABEL_DOMAIN,
    LABEL_NONCE,
    LABEL_REQUEST_DIGEST,
    LABEL_ROLE,
    CandidateSpec,
    SpecValidationError,
    compute_labels_digest,
    validate_image_ref,
)
from kora.plugins.runtime.docker.spec import contains_forbidden_mount_path

DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64
IMAGE_REF = f"ghcr.io/realkarych/kora-worker@{DIGEST_A}"
NONCE = "0123456789abcdef0123456789abcdef"


def _make_spec(
    *,
    image: str = IMAGE_REF,
    user: str = "65534:65534",
    pids_limit: int = 32,
    memory_bytes: int = 64 * 1024 * 1024,
    entrypoint: tuple[str, ...] = ("/usr/local/bin/python3", "-I"),
    cmd: tuple[str, ...] = (),
    env: tuple[str, ...] = (),
    role: str = "candidate",
) -> CandidateSpec:
    return CandidateSpec(
        image=image,
        container_name="kora-cand-0123456789abcdef",
        volume_name="kora-work-0123456789abcdef",
        domain="domain-1",
        attempt="attempt-1",
        request_digest=DIGEST_B,
        nonce=NONCE,
        entrypoint=entrypoint,
        user=user,
        pids_limit=pids_limit,
        memory_bytes=memory_bytes,
        role=role,
        cmd=cmd,
        env=env,
    )


def test_build_hardened_candidate_payload() -> None:
    spec = _make_spec(cmd=("-c", "pass"), env=("KORA_MODE=offline",))

    payload = spec.to_engine_payload()

    assert payload["Image"] == IMAGE_REF
    assert payload["User"] == "65534:65534"
    assert payload["WorkingDir"] == "/work"
    assert payload["Entrypoint"] == ["/usr/local/bin/python3", "-I"]
    assert payload["Cmd"] == ["-c", "pass"]
    assert payload["Env"] == ["KORA_MODE=offline"]
    assert payload["Volumes"] == {"/work": {}}
    assert payload["Labels"] == {
        LABEL_DOMAIN: "domain-1",
        LABEL_ATTEMPT: "attempt-1",
        LABEL_REQUEST_DIGEST: DIGEST_B,
        LABEL_NONCE: NONCE,
        LABEL_ROLE: "candidate",
    }
    host = cast(dict[str, object], payload["HostConfig"])
    assert host["NetworkMode"] == "none"
    assert host["PidMode"] == "private"
    assert host["IpcMode"] == "private"
    assert host["Privileged"] is False
    assert host["ReadonlyRootfs"] is True
    assert host["CapDrop"] == ["ALL"]
    assert host["CapAdd"] == []
    assert host["SecurityOpt"] == ["no-new-privileges:true"]
    assert host["RestartPolicy"] == {"Name": "no"}
    assert host["LogConfig"] == {"Type": "none"}
    assert host["PidsLimit"] == 32
    assert host["Memory"] == 64 * 1024 * 1024
    assert host["Binds"] == []
    assert host["Mounts"] == [
        {
            "Type": "volume",
            "Source": "kora-work-0123456789abcdef",
            "Target": "/work",
            "ReadOnly": False,
        }
    ]
    assert spec.image_digest == DIGEST_A
    assert spec.labels_digest == compute_labels_digest(spec.labels)


@pytest.mark.parametrize(
    "image",
    [
        "python:3.11",
        "python:latest",
        "ghcr.io/realkarych/kora-worker",
        f"ghcr.io/realkarych/kora-worker:v1@{DIGEST_A}",
        DIGEST_A,
        "ghcr.io/realkarych/kora-worker@sha256:abcd",
        f"GHCR.IO/realkarych/kora-worker@{DIGEST_A}",
        "",
    ],
)
def test_rejects_floating_or_invalid_image_references(image: str) -> None:
    expected = "immutable repository@sha256"

    with pytest.raises(SpecValidationError, match=expected):
        validate_image_ref(image)


@pytest.mark.parametrize(
    "image",
    [
        f"python@{DIGEST_A}",
        f"localhost:5000/kora/worker@{DIGEST_A}",
        f"ghcr.io/realkarych/kora-worker@{DIGEST_A}",
    ],
)
def test_accepts_pinned_image_references(image: str) -> None:
    target = image

    ref, digest = validate_image_ref(target)

    assert ref == target
    assert digest == DIGEST_A


@pytest.mark.parametrize(
    "user",
    ["0:0", "0:1000", "1000:0", "root", "nobody", "1000", ""],
)
def test_rejects_root_or_non_numeric_user(user: str) -> None:
    expected = "non-root numeric"

    with pytest.raises(SpecValidationError, match=expected):
        _make_spec(user=user)


def test_rejects_invalid_limits_env_and_entrypoint() -> None:
    bad_pids = 0
    bad_memory = 1024

    with pytest.raises(SpecValidationError, match="pids_limit"):
        _make_spec(pids_limit=bad_pids)
    with pytest.raises(SpecValidationError, match="memory_bytes"):
        _make_spec(memory_bytes=bad_memory)
    with pytest.raises(SpecValidationError, match="entrypoint"):
        _make_spec(entrypoint=())
    with pytest.raises(SpecValidationError, match="environment"):
        _make_spec(env=("BAD_NO_EQUALS",))


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/var/run/docker.sock", True),
        ("/run/docker/containerd.sock", True),
        ("/var/run/DOCKER.SOCK", True),
        ("/work", False),
        ("kora-work-abc", False),
    ],
)
def test_detects_forbidden_mount_paths(path: str, expected: bool) -> None:
    candidate = path

    flagged = contains_forbidden_mount_path(candidate)

    assert flagged is expected
