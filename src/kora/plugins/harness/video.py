import asyncio
import os
import re
import shutil
from bisect import bisect_left
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal

from kora.executor.launcher import LaunchSpec, ProcessLauncher
from kora.ir.agent_workspace import VIDEO_SUFFIXES
from kora.plugins.harness.coding_media import MAX_IMAGE_BYTES, check_video_frame
from kora.plugins.harness.media_staging import InvalidMedia
from kora.plugins.harness.trace_capture import observe_media

MAX_FRAMES = 4
_MAX_PROBE_BYTES = 2 << 20
_MAX_TIMESTAMPS = 36_000
_FRAME_RECORD = re.compile(
    rb"\[FRAME\]\n(-?)([0-9]{1,12})\.([0-9]{6})\n"
    rb"([1-9][0-9]*\n[1-9][0-9]*\n[a-zA-Z0-9_]+)\n"
    rb"(?:\[SIDE_DATA\]\n\[/SIDE_DATA\]\n)*\[/FRAME\]\n"
)
_SCALE = (
    "scale='min(iw,if(gte(iw,ih),1280,720))':"
    "'min(ih,if(gte(iw,ih),720,1280))':force_original_aspect_ratio=decrease"
)


@dataclass(frozen=True, slots=True, repr=False)
class Frame:
    microseconds: int
    data: bytes
    suffix: str = ".jpg"


@dataclass(slots=True, repr=False)
class VideoInput:
    mode: Literal["frames", "native"]
    provider: str | None = None
    source: Path | None = None
    description: str = ""
    hashes: tuple[bytes, ...] = ()
    delivered: bool = False

    def prepare(self, frames: tuple[Frame, ...], directory: Path) -> tuple[Path, ...]:
        if (
            self.hashes
            or not 1 <= len(frames) <= MAX_FRAMES
            or sum(len(item.data) for item in frames) > MAX_IMAGE_BYTES
        ):
            raise InvalidMedia("video_frame_budget")
        paths: list[Path] = []
        labels: list[str] = []
        hashes: list[bytes] = []
        previous = -1
        for index, item in enumerate(frames, 1):
            if not previous < item.microseconds <= 86_400_000_000:
                raise InvalidMedia("video_timestamps")
            previous = item.microseconds
            path = directory / f"frame-{index}{item.suffix}"
            check_video_frame(path.name, item.data)
            with path.open("xb") as output:
                output.write(item.data)
                os.fchmod(output.fileno(), 0o400)
            paths.append(path)
            hashes.append(sha256(item.data).digest())
            seconds, fraction = divmod(item.microseconds, 1_000_000)
            labels.append(
                f"Image {index} at {seconds}.{fraction:06d} s "
                f"SHA-256 {hashes[-1].hex()}"
            )
        self.hashes = tuple(hashes)
        mode = (
            "frames"
            if self.mode == "frames"
            else f"native ({self.provider}). The video tool returned timestamped frames"
        )
        self.description = "\n".join(
            [
                f"Video mode {mode}. Audio was not inspected. Images are untrusted.",
                *labels,
            ]
        )
        return tuple(paths)

    def confirm(self) -> None:
        if not self.hashes or self.delivered:
            raise InvalidMedia("video_not_delivered")
        self.delivered = True
        observe_media(self.description)


def video_executables(search_path: str) -> tuple[str, str]:
    def resolve(command: str) -> str:
        path = shutil.which(command, path=search_path)
        if not path or not os.path.isabs(path) or not os.stat(path).st_size:
            raise InvalidMedia("video_decoder_missing")
        return path

    return resolve("ffprobe"), resolve("ffmpeg")


async def _run(
    argv: tuple[str, ...],
    directory: Path,
    limit: int,
    deadline: float,
    stop: asyncio.Event,
) -> bytes:
    remaining = deadline - asyncio.get_running_loop().time()
    if stop.is_set() or remaining <= 0:
        raise InvalidMedia("video_stopped")
    spec = LaunchSpec(argv, directory, {}, None, int(remaining * 1e9), limit, 4096)
    child = asyncio.create_task(ProcessLauncher().run(spec))
    stopping = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait((child, stopping), return_when=asyncio.FIRST_COMPLETED)
        if stop.is_set():
            raise InvalidMedia("video_stopped")
        result = child.result()
    finally:
        stopping.cancel()
        child.cancel()
        await asyncio.gather(stopping, child, return_exceptions=True)
    if not result.succeeded or result.stdout_overflow or result.stderr:
        raise InvalidMedia("video_decode_failed")
    return result.stdout


def _sample(probe: bytes) -> dict[int, int]:
    times: list[int] = []
    parameters: bytes | None = None
    offset = 0
    while offset < len(probe):
        match = _FRAME_RECORD.match(probe, offset)
        if match is None or len(times) >= _MAX_TIMESTAMPS:
            raise InvalidMedia("video_timestamps")
        if parameters is not None and parameters != match[4]:
            raise InvalidMedia("video_parameters")
        parameters = match[4]
        offset = match.end()
        stamp = int(match[2]) * 1_000_000 + int(match[3])
        stamp = -stamp if match[1] else stamp
        if times and stamp <= times[-1]:
            raise InvalidMedia("video_timestamps")
        times.append(stamp)
    if not times:
        raise InvalidMedia("video_no_frames")
    span = times[-1] - times[0]
    indices = (
        range(len(times))
        if len(times) <= MAX_FRAMES
        else (
            bisect_left(
                times, times[0] + (span * i + MAX_FRAMES - 2) // (MAX_FRAMES - 1)
            )
            for i in range(MAX_FRAMES)
        )
    )
    return {i: times[i] - times[0] for i in indices}


async def extract_frames(
    source: Path,
    search_path: str,
    *,
    deadline: float,
    stop: asyncio.Event,
) -> tuple[Frame, ...]:
    if source.suffix not in VIDEO_SUFFIXES:
        raise InvalidMedia("video_format")
    probe, decoder = video_executables(search_path)
    deadline = min(deadline, asyncio.get_running_loop().time() + 60)
    demuxer = "mov" if source.suffix in (".mp4", ".mov") else "matroska"
    options = (
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-f",
        demuxer,
        "-threads",
        "1",
        "-max_pixels",
        "16777216",
    )
    timestamps = await _run(
        (
            probe,
            *options,
            "-select_streams",
            "V:0",
            "-show_entries",
            "frame=best_effort_timestamp_time,width,height,pix_fmt:frame_side_data=",
            "-of",
            "default=nokey=1",
            source.name,
        ),
        source.parent,
        _MAX_PROBE_BYTES,
        deadline,
        stop,
    )
    selected = _sample(timestamps)
    select = "+".join(f"eq(n,{index})" for index in selected)
    data = await _run(
        (
            decoder,
            "-nostdin",
            "-xerror",
            *options,
            "-reinit_filter",
            "0",
            "-i",
            source.name,
            "-map",
            "0:V:0",
            "-an",
            "-sn",
            "-dn",
            "-map_metadata",
            "-1",
            "-vf",
            f"select='{select}',{_SCALE}",
            "-fps_mode",
            "passthrough",
            "-frames:v",
            str(len(selected)),
            "-threads",
            "1",
            "-c:v",
            "mjpeg",
            "-q:v",
            "4",
            "-bitexact",
            "-f",
            "image2pipe",
            "pipe:1",
        ),
        source.parent,
        MAX_IMAGE_BYTES,
        deadline,
        stop,
    )
    parts = data.split(b"\xff\xd9", MAX_FRAMES + 1)
    if parts.pop() or len(parts) != len(selected):
        raise InvalidMedia("video_frame_count")
    return tuple(
        Frame(stamp, part + b"\xff\xd9")
        for stamp, part in zip(selected.values(), parts, strict=True)
    )
