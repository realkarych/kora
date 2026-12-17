import os
from pathlib import Path
from typing import Annotated, Final, Literal

from pydantic import Field

from kora.plugins.harness.pi.installation import (
    InstallationRefused,
    PiInstallation,
    verify_pi_installation,
)
from kora.protocols.common import BoundaryModel
from kora.protocols.metadata import parse_config_schema
from kora.protocols.time import Clock

MODEL: Final = "claude-sonnet-5-5"
ORIGIN: Final = "https://api.anthropic.com"
NODE = {
    ("Darwin", "arm64"): (
        "darwin-arm64",
        "83f766c7d54f39f0f8f99bf6ae4364c1db505399c2fb270155d3d975d2789c37",
    ),
    ("Linux", "x86_64"): (
        "linux-x64",
        "33a44002e9325102d5c6b62ded489d780fa5de598991538bc3c83187718ce48f",
    ),
}
SDK = {
    "pi-ai": "16c94908ebbea894905ce77a44ed8883ec45ca698200627a278342efc774c900",
    "pi-coding-agent": (
        "ab92bd8e2927d7e19cae49ab1193430cf8482f924b08aa6f2b670f9d79bfdd7f"
    ),
}


class PiSelection(BoundaryModel):
    platform: Literal["darwin-arm64", "linux-x64"]
    root: Annotated[str, Field(min_length=2, max_length=2048)]
    manifest_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

    def verify(self, cutoff_ns: int, clock: Clock) -> PiInstallation:
        host = os.uname()
        target = NODE.get((host.sysname, host.machine))
        root = Path(self.root)
        if (
            target is None
            or target[0] != self.platform
            or root.anchor != "/"
            or str(root) != self.root
            or ".." in root.parts
        ):
            raise InstallationRefused()
        kit = verify_pi_installation(
            root,
            cutoff_ns,
            clock,
            expected_digest=self.manifest_sha256,
            stable_placement=True,
        )
        kit.require_file("node", target[1])
        for package, digest in SDK.items():
            kit.require_file(
                f"bridge/node_modules/@earendil-works/{package}/package.json", digest
            )
        return kit


class PiCredentials(BoundaryModel):
    ANTHROPIC_API_KEY: Annotated[
        str, Field(pattern=r"^secret://file/[A-Z_][A-Z0-9_]{0,127}$")
    ]


class PiDeployment(BoundaryModel):
    installation: PiSelection
    credentials: PiCredentials


CONFIG_SCHEMA = parse_config_schema(PiDeployment.model_json_schema())
