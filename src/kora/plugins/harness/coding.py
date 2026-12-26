from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True, repr=False)
class CodingWorkspace:
    root: Path
    images: tuple[Path, ...]
    skills: tuple[Path, ...]
    search_path: str
    mcp: bool
