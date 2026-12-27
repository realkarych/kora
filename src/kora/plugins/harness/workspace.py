from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True, repr=False)
class AgentWorkspace:
    root: Path
    images: tuple[Path, ...]
    skills: tuple[Path, ...]
    search_path: str
    mcp: bool

    @classmethod
    def scratch(cls, root: Path, search_path: str) -> "AgentWorkspace":
        root.mkdir(mode=0o700)
        return cls(root, (), (), search_path, False)
