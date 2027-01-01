import re
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from kora.plugins.harness.video import VideoInput


def checked_features(names: object) -> tuple[str, ...]:
    if not isinstance(names, tuple | list):
        raise ValueError("invalid_disabled_features")
    values = cast(tuple[object, ...] | list[object], names)
    if len(values) > 32:
        raise ValueError("invalid_disabled_features")
    checked: list[str] = []
    for name in values:
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name)
            or name in checked
        ):
            raise ValueError("invalid_disabled_features")
        checked.append(name)
    return tuple(checked)


@dataclass(frozen=True, slots=True, repr=False)
class AgentWorkspace:
    root: Path
    images: tuple[Path, ...]
    skills: tuple[Path, ...]
    search_path: str
    mcp: bool
    media: tuple[Path, ...] = ()
    mcp_servers: tuple[str, ...] = ()
    disabled_features: tuple[str, ...] = ()
    skills_root: Path | None = None
    images_root: Path | None = None
    video: VideoInput | None = None

    def permits_no_tools(self) -> bool:
        return (
            not self.mcp
            and not self.mcp_servers
            and not self.skills
            and not self.media
            and (self.video is None or self.video.mode == "frames")
        )

    def __post_init__(self) -> None:
        checked_features(self.disabled_features)

    @classmethod
    def scratch(
        cls,
        root: Path,
        search_path: str,
        *,
        images: tuple[Path, ...] = (),
        skills: tuple[Path, ...] = (),
        media: tuple[Path, ...] = (),
        mcp: bool = False,
        mcp_servers: tuple[str, ...] = (),
        disabled_features: tuple[str, ...] = (),
    ) -> "AgentWorkspace":
        workspace = cls(
            root,
            images,
            skills,
            search_path,
            mcp,
            media,
            mcp_servers,
            disabled_features,
        )
        root.mkdir(mode=0o700)
        return workspace
