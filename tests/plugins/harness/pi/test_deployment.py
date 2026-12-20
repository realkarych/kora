import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from kora.plugins.harness.pi.deployment import (
    CONFIG_SCHEMA,
    MODEL,
    NODE,
    ORIGIN,
    SDK,
    PiCredentials,
    PiDeployment,
    PiSelection,
)
from kora.plugins.harness.pi.installation import InstallationRefused
from kora.protocols.time import SystemClock

VALID_DIGEST = "a" * 64
VALID_CONFIG = {
    "installation": {
        "platform": "darwin-arm64",
        "root": "/opt/kora/pi",
        "manifest_sha256": VALID_DIGEST,
    },
    "credentials": {
        "ANTHROPIC_API_KEY": "secret://file/ANTHROPIC_API_KEY",
    },
}


def test_deployment_constants_and_schema_shape() -> None:
    properties = CONFIG_SCHEMA["properties"]

    assert MODEL == "claude-sonnet-5-5"
    assert ORIGIN == "https://api.anthropic.com"
    assert set(NODE) == {("Darwin", "arm64"), ("Linux", "x86_64")}
    assert set(SDK) == {"pi-ai", "pi-coding-agent"}
    assert CONFIG_SCHEMA["additionalProperties"] is False
    assert isinstance(properties, dict)
    assert set(properties) == {"installation", "credentials"}


@pytest.mark.parametrize("platform", ["darwin-arm64", "linux-x64"])
def test_deployment_accepts_supported_platforms(platform: str) -> None:
    payload = {
        **VALID_CONFIG,
        "installation": {**VALID_CONFIG["installation"], "platform": platform},
    }

    parsed = PiDeployment.model_validate(payload)

    assert parsed.installation.platform == platform
    assert parsed.installation.root == "/opt/kora/pi"
    assert parsed.installation.manifest_sha256 == VALID_DIGEST
    assert parsed.credentials.ANTHROPIC_API_KEY == "secret://file/ANTHROPIC_API_KEY"


@pytest.mark.parametrize(
    "installation",
    [
        {
            "platform": "windows-x64",
            "root": "/opt/kora/pi",
            "manifest_sha256": VALID_DIGEST,
        },
        {"platform": "darwin-arm64", "root": "/", "manifest_sha256": VALID_DIGEST},
        {
            "platform": "darwin-arm64",
            "root": "/" + "a" * 2048,
            "manifest_sha256": VALID_DIGEST,
        },
        {
            "platform": "darwin-arm64",
            "root": "/opt/kora/pi",
            "manifest_sha256": "A" * 64,
        },
        {
            "platform": "darwin-arm64",
            "root": "/opt/kora/pi",
            "manifest_sha256": "a" * 63,
        },
        {
            "platform": "darwin-arm64",
            "root": "/opt/kora/pi",
            "manifest_sha256": VALID_DIGEST,
            "extra": "rejected",
        },
    ],
    ids=[
        "unsupported-platform",
        "root-too-short",
        "root-too-long",
        "uppercase-digest",
        "short-digest",
        "extra-field",
    ],
)
def test_selection_rejects_invalid_fields(installation: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        PiSelection.model_validate(installation)


@pytest.mark.parametrize(
    "secret_ref",
    [
        "",
        "sk-ant-api03-raw-secret",
        "secret://env/ANTHROPIC_API_KEY",
        "secret://file/lowercase",
        "secret://file/1LEADING_DIGIT",
        "secret://file/" + "A" * 129,
    ],
    ids=["empty", "raw-key", "wrong-scheme", "lowercase", "leading-digit", "too-long"],
)
def test_credentials_reject_invalid_secret_references(secret_ref: str) -> None:
    with pytest.raises(ValidationError):
        PiCredentials.model_validate({"ANTHROPIC_API_KEY": secret_ref})


def test_deployment_rejects_extra_top_level_fields() -> None:
    payload = {**VALID_CONFIG, "unexpected": True}

    with pytest.raises(ValidationError):
        PiDeployment.model_validate(payload)


@pytest.mark.parametrize(
    "root",
    [
        "relative/pi",
        "/opt/kora/pi/",
        "/opt//kora/pi",
        "/opt/kora/../pi",
    ],
    ids=[
        "relative-root",
        "trailing-slash",
        "non-normalized-root",
        "parent-traversal",
    ],
)
def test_selection_verify_refuses_invalid_paths(root: str) -> None:
    host = os.uname()
    platform = NODE.get((host.sysname, host.machine))
    selected = platform[0] if platform is not None else "darwin-arm64"
    selection = PiSelection.model_validate(
        {"platform": selected, "root": root, "manifest_sha256": VALID_DIGEST}
    )
    clock = SystemClock()

    with pytest.raises(InstallationRefused, match="pi_installation_refused"):
        selection.verify(clock.monotonic_ns() + 5_000_000_000, clock)


def test_selection_verify_refuses_mismatched_platform_and_missing_root(
    tmp_path: Path,
) -> None:
    host = os.uname()
    current = NODE.get((host.sysname, host.machine))
    mismatched = (
        "linux-x64"
        if current is not None and current[0] == "darwin-arm64"
        else "darwin-arm64"
    )
    wrong_platform = PiSelection.model_validate(
        {
            "platform": mismatched,
            "root": "/opt/kora/pi",
            "manifest_sha256": VALID_DIGEST,
        }
    )
    missing_root = PiSelection.model_validate(
        {
            "platform": current[0] if current is not None else "darwin-arm64",
            "root": str(tmp_path.resolve() / "missing"),
            "manifest_sha256": VALID_DIGEST,
        }
    )
    clock = SystemClock()
    cutoff = clock.monotonic_ns() + 5_000_000_000

    with pytest.raises(InstallationRefused, match="pi_installation_refused"):
        wrong_platform.verify(cutoff, clock)
    with pytest.raises(InstallationRefused, match="pi_installation_refused"):
        missing_root.verify(cutoff, clock)
