import json
import os
import tempfile
from pathlib import Path
from typing import Final

from kora.executor.launcher import run_sync
from kora.plugins.vcs.git.environment import git_environment
from kora.plugins.vcs.local import PinnedRemote, RemoteRefused, remote_path
from kora.protocols.deadlines import NANOSECONDS_PER_SECOND

BARE_TIMEOUT_NS: Final[int] = 30 * NANOSECONDS_PER_SECOND


class ReviewRepository(PinnedRemote):
    def __init__(self, path: str) -> None:
        if not path.startswith("/") or path.endswith("/*") or remote_path(path) != path:
            raise RemoteRefused("remote_form_refused")
        root = Path(path)
        if (
            os.path.lexists(root / ".git")
            or os.path.lexists(root / "commondir")
            or any(
                (root / entry).is_symlink()
                for entry in ("config", "HEAD", "objects", "refs")
            )
        ):
            raise RemoteRefused("remote_path_aliased")
        super().__init__(path)

    def ownership_config(self, home: Path) -> str:
        directory = json.dumps(self.path, ensure_ascii=False)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=home, delete=False
        ) as config:
            config.write(f"[safe]\n\tdirectory = {directory}\n")
            return config.name


def check_bare(path: str, git: str, home: Path) -> None:
    root = Path(path)
    if not (
        (root / "HEAD").is_file()
        and (root / "objects").is_dir()
        and (root / "refs").is_dir()
    ):
        raise RemoteRefused("remote_not_bare")
    completed = run_sync(
        (git, f"--git-dir={path}", "rev-parse", "--is-bare-repository"),
        home,
        git_environment(git, str(home), ()),
        BARE_TIMEOUT_NS,
    )
    if completed.exit_code != 0 or completed.stdout.strip() != b"true":
        raise RemoteRefused("remote_not_bare")
