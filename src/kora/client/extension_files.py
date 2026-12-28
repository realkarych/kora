import os
import re
from pathlib import Path
from secrets import token_hex

from kora.client.personal import private_descriptor, state_root
from kora.models.run_events import ULID_PATTERN

MODULE_BYTES = 65536
SECRET_BYTES = 4096


def binding_file(version: str, node: str, alias: str | None) -> str:
    if not re.fullmatch(ULID_PATTERN, version) or not re.fullmatch(
        "[a-z][a-z0-9_]{0,63}", node
    ):
        raise ValueError("invalid extension target")
    if alias is not None and not re.fullmatch("[a-z][a-z0-9_]{0,63}", alias):
        raise ValueError("invalid secret alias")
    return f"extension-{version}-{node}." + (
        "module" if alias is None else "secret-" + alias
    )


def provision(directory: Path, name: str, value: bytes | None) -> None:
    with state_root(directory) as root:
        if value is None:
            with private_descriptor(name, parent=root):
                os.unlink(name, dir_fd=root)
        else:
            temporary = ".install-" + token_hex(16)
            with private_descriptor(
                temporary, parent=root, flags=os.O_WRONLY | os.O_CREAT | os.O_EXCL
            ) as fd:
                try:
                    if os.write(fd, value) != len(value):
                        raise OSError("short write")
                    os.fsync(fd)
                    os.replace(temporary, name, src_dir_fd=root, dst_dir_fd=root)
                finally:
                    try:
                        os.unlink(temporary, dir_fd=root)
                    except FileNotFoundError:
                        pass
        os.fsync(root)
