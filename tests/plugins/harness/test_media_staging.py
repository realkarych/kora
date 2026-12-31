import errno
import os
import resource
import signal
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from kora.plugins.harness.media_staging import InvalidMedia, stage_media
from kora.plugins.harness.workspace import AgentWorkspace
from tests.plugins.harness.test_coding_media import JPEG_FRAME, SCREEN, WEBP_FRAME

MP4 = b"\x00\x00\x00\x10ftypisom" + bytes(4)
EBML = b"\x1a\x45\xdf\xa3\x8b\x42\x82"


@pytest.mark.parametrize(
    ("suffix", "data"),
    [
        (".MP4", MP4 + bytes(2**20)),
        (".webm", EBML + b"\x84webm"),
        (".mkv", EBML + b"\x88matroska"),
        (".mov", MP4.replace(b"isom", b"qt  ")),
        (".m4a", MP4.replace(b"isom", b"M4A ")),
        (".wav", b"RIFF" + bytes(4) + b"WAVE"),
        (".mp3", b"ID3\x04" + bytes(6)),
        (".ogg", b"OggS" + bytes(23)),
        (".png", SCREEN.read_bytes()),
        (".jpg", JPEG_FRAME),
        (".jpeg", JPEG_FRAME),
        (".webp", WEBP_FRAME + bytes(10)),
    ],
)
def test_private_copy_outside_checkout_is_removed_with_the_run(
    tmp_path: Path, suffix: str, data: bytes
) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").touch()
    original = checkout / ("private name" + suffix)
    original.write_bytes(data)

    with TemporaryDirectory(dir=tmp_path) as root:
        (copy,) = stage_media((original,), Path(root))
        original.write_bytes(b"changed")
        contents = copy.read_bytes()
        permissions = copy.stat().st_mode & 0o777
        directory = copy.parent.stat().st_mode & 0o777

    assert contents == data
    assert permissions == 0o400
    assert directory == 0o700
    assert "private" not in copy.name
    assert not copy.is_relative_to(checkout)
    assert not copy.exists()
    assert set(checkout.iterdir()) == {original, checkout / ".git"}


@pytest.mark.parametrize(
    ("suffix", "data"),
    [
        (".txt", MP4),
        (".mp4", MP4.replace(b"isom", b"M4A ")),
        (".webm", EBML + b"\x88matroska"),
        (".mp3", b"ID3"),
        (".ogg", b""),
        (".wav", b"RIFF" + bytes(4) + b"WEBP"),
        (".jpeg", MP4),
        (".mov", b"unrecognized"),
    ],
)
def test_rejects_mismatched_media(tmp_path: Path, suffix: str, data: bytes) -> None:
    source = tmp_path / ("private" + suffix)
    source.write_bytes(data)

    with pytest.raises(InvalidMedia) as caught:
        stage_media((source,), tmp_path)

    assert "private" not in str(caught.value)
    assert not (tmp_path / "media").exists()


@pytest.mark.parametrize("kind", ["link", "fifo", "directory"])
def test_only_stages_regular_files(tmp_path: Path, kind: str) -> None:
    source = tmp_path / "source.mp4"
    if kind == "link":
        target = tmp_path / "target.mp4"
        target.write_bytes(MP4)
        source.symlink_to(target)
    elif kind == "fifo":
        os.mkfifo(source)
    else:
        source.mkdir()

    with pytest.raises((InvalidMedia, OSError)):
        stage_media((source,), tmp_path)

    assert not (tmp_path / "media").exists()


def test_empty_batch_leaves_run_untouched(tmp_path: Path) -> None:
    directory = tmp_path / "media"

    result = stage_media((), tmp_path)

    assert result == ()
    assert not directory.exists()


def test_media_count_is_bounded_before_copying(tmp_path: Path) -> None:
    source = tmp_path / "movie.mp4"
    source.write_bytes(MP4)

    with pytest.raises(InvalidMedia, match="media_count"):
        stage_media((source,) * 17, tmp_path)
    staged = stage_media((source,) * 16, tmp_path)

    assert len(staged) == 16
    assert all(path.read_bytes() == MP4 for path in staged)


def test_failed_batch_can_retry_in_same_run_root(tmp_path: Path) -> None:
    first, second = tmp_path / "first.mp4", tmp_path / "second.mp4"
    first.write_bytes(MP4)
    second.write_bytes(b"invalid")

    with pytest.raises(InvalidMedia, match="media_format"):
        stage_media((first, second), tmp_path)
    second.write_bytes(MP4)
    staged = stage_media((first, second), tmp_path)

    assert [path.read_bytes() for path in staged] == [MP4, MP4]


def stage_with_short_write(source: Path) -> None:
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (8, 8))
    stage_media((source,), source.parent)


def test_partial_write_can_retry_in_same_run_root(tmp_path: Path) -> None:
    source = tmp_path / "movie.mp4"
    source.write_bytes(MP4)
    context = get_context("spawn")

    with (
        ProcessPoolExecutor(max_workers=1, mp_context=context) as pool,
        pytest.raises(OSError, match=os.strerror(errno.EFBIG)) as failure,
    ):
        pool.submit(stage_with_short_write, source).result(timeout=10)
    (staged,) = stage_media((source,), tmp_path)

    assert failure.value.errno == errno.EFBIG
    assert staged.read_bytes() == MP4


def test_staging_preserves_an_existing_directory(tmp_path: Path) -> None:
    source = tmp_path / "movie.mp4"
    source.write_bytes(MP4)
    (staged,) = stage_media((source,), tmp_path)

    with pytest.raises(FileExistsError):
        stage_media((source,), tmp_path)

    assert staged.read_bytes() == MP4


@pytest.mark.parametrize("git_marker", ["file", "directory"])
def test_rejects_staging_inside_a_worktree(tmp_path: Path, git_marker: str) -> None:
    marker = tmp_path / ".git"
    if git_marker == "file":
        marker.touch()
    else:
        marker.mkdir()
    run = tmp_path / "nested/run"
    run.mkdir(parents=True)

    with pytest.raises(InvalidMedia, match="media_in_worktree"):
        stage_media((tmp_path / "video.mp4",), run)

    assert not list(run.iterdir())


@pytest.mark.parametrize(("per_file", "total"), [(15, 32), (16, 31)])
def test_enforces_individual_and_cumulative_limits(
    tmp_path: Path, per_file: int, total: int
) -> None:
    source = tmp_path / "movie.mp4"
    source.write_bytes(MP4)

    with (
        TemporaryDirectory(dir=tmp_path) as root,
        pytest.raises(InvalidMedia, match="media_size_or_type"),
    ):
        stage_media(
            (source, source), Path(root), max_file_bytes=per_file, max_total_bytes=total
        )

    assert not Path(root).exists()
    assert source.read_bytes() == MP4


def test_scratch_carries_selected_inputs_without_copying_into_workspace(
    tmp_path: Path,
) -> None:
    root = tmp_path / "work"
    video = tmp_path / "video.mp4"
    video.write_bytes(MP4)
    media = stage_media((video,), tmp_path)

    workspace = AgentWorkspace.scratch(
        root,
        "/bin",
        images=(SCREEN,),
        skills=(tmp_path / "SKILL.md",),
        media=media,
        mcp=True,
        mcp_servers=("video",),
        disabled_features=("hooks",),
    )

    assert workspace.media == media
    assert workspace.images == (SCREEN,)
    assert workspace.skills == (tmp_path / "SKILL.md",)
    assert workspace.mcp
    assert workspace.mcp_servers == ("video",)
    assert workspace.disabled_features == ("hooks",)
    assert not list(root.iterdir())
