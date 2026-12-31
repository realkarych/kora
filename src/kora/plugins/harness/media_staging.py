import os
import shutil
import stat
from contextlib import ExitStack
from pathlib import Path

from kora.plugins.harness.coding_media import MAX_IMAGE_BYTES, InvalidImage, check_image

MAX_FILES = 16
MAX_FILE_BYTES = 256 << 20
MAX_TOTAL_BYTES = 512 << 20
MEDIA_TYPES = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


class InvalidMedia(ValueError):
    pass


def _matches(suffix: str, data: bytes) -> bool:
    if suffix in (".mp4", ".mov", ".m4a"):
        size = int.from_bytes(data[:4])
        if data[4:8] != b"ftyp" or not 16 <= size <= len(data):
            return False
        brand = data[8:12]
        if suffix == ".mov":
            return brand == b"qt  "
        if suffix == ".m4a":
            return brand in (b"M4A ", b"M4B ")
        return brand in (b"isom", b"mp41", b"mp42", b"avc1", b"M4V ", b"dash") or (
            brand[:3] == b"iso" and brand[3:].isdigit()
        )
    if suffix in (".webm", ".mkv"):
        tag = b"\x42\x82\x84webm" if suffix == ".webm" else b"\x42\x82\x88matroska"
        return data.startswith(b"\x1a\x45\xdf\xa3") and tag in data[:4096]
    if suffix == ".wav":
        return data.startswith(b"RIFF") and data[8:12] == b"WAVE"
    if suffix == ".ogg":
        return data.startswith(b"OggS\x00") and len(data) >= 27
    if suffix == ".mp3":
        return (len(data) >= 10 and data.startswith(b"ID3")) or (
            len(data) >= 4 and data[0] == 255 and data[1] & 0xE6 == 0xE2
        )
    try:
        return check_image("media" + suffix, data) == MEDIA_TYPES[suffix]
    except InvalidImage:
        return False


def _copy(source: Path, target: Path, limit: int) -> int:
    def open_source(path: str, flags: int) -> int:
        return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(source, "rb", opener=open_source) as stream:
        before = os.fstat(stream.fileno())
        size = before.st_size
        if not stat.S_ISREG(before.st_mode) or not 0 < size <= limit:
            raise InvalidMedia("media_size_or_type")
        first = stream.read(min(size, MAX_IMAGE_BYTES))
        if not _matches(target.suffix, first):
            raise InvalidMedia("media_format")
        with target.open("xb") as output:
            output.write(first)
            remaining = size - len(first)
            while remaining:
                block = stream.read(min(remaining, 1 << 20))
                if not block:
                    raise InvalidMedia("media_changed")
                output.write(block)
                remaining -= len(block)
            after = os.fstat(stream.fileno())
            if stream.read(1) or before.st_ctime_ns != after.st_ctime_ns:
                raise InvalidMedia("media_changed")
            os.fchmod(output.fileno(), 0o400)
        return size


def stage_media(
    sources: tuple[Path, ...],
    run_root: Path,
    *,
    max_file_bytes: int = MAX_FILE_BYTES,
    max_total_bytes: int = MAX_TOTAL_BYTES,
) -> tuple[Path, ...]:
    """Copy attachments into a fresh directory owned by the run's cleanup scope."""
    if not sources:
        return ()
    if len(sources) > MAX_FILES:
        raise InvalidMedia("media_count")
    root = run_root.resolve(strict=True)
    for parent in (root, *root.parents):
        try:
            (parent / ".git").lstat()
        except FileNotFoundError:
            continue
        raise InvalidMedia("media_in_worktree")
    directory = root / "media"
    staged: list[Path] = []
    remaining = max_total_bytes
    with ExitStack() as cleanup:
        directory.mkdir(mode=0o700)
        cleanup.callback(shutil.rmtree, directory)
        for index, source in enumerate(sources):
            suffix = source.suffix.lower()
            if suffix not in MEDIA_TYPES:
                raise InvalidMedia("media_format")
            target = directory / f"{index}{suffix}"
            limit = min(max_file_bytes, remaining)
            if MEDIA_TYPES[suffix].startswith("image/"):
                limit = min(limit, MAX_IMAGE_BYTES)
            remaining -= _copy(source, target, limit)
            staged.append(target)
        cleanup.pop_all()
    return tuple(staged)
