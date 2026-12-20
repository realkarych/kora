import importlib.metadata
import zipfile
from pathlib import Path

import pytest
from packaging.tags import sys_tags

from tests.support.provider_tooling import locked_payload_wheel


def test_private_wheel_preserves_the_installed_payload(tmp_path: Path) -> None:
    installed = importlib.metadata.distribution("packaging")
    payload = "packaging/tags.py"
    source = Path(str(installed.locate_file(payload)))

    locked_payload_wheel(installed, tmp_path, frozenset(sys_tags()))

    (wheel,) = tmp_path.glob("*.whl")
    with zipfile.ZipFile(wheel) as archive:
        assert archive.getinfo(payload).compress_type == zipfile.ZIP_STORED
        assert archive.read(payload) == source.read_bytes()
        assert archive.testzip() is None


def test_private_wheel_requires_a_compatible_tag(tmp_path: Path) -> None:
    installed = importlib.metadata.distribution("packaging")

    with pytest.raises(ValueError, match="no compatible wheel tag"):
        locked_payload_wheel(installed, tmp_path, frozenset())

    assert not list(tmp_path.iterdir())
