import asyncio
import base64
import json
import sys
from hashlib import sha256
from pathlib import Path

import pytest

from kora.ir.json import JsonObject
from kora.plugins.harness.claude.personal import claude_input
from kora.plugins.harness.codex.personal import PersonalTurnError, TurnStage
from kora.plugins.harness.coding_media import MAX_IMAGE_BYTES, InvalidImage
from kora.plugins.harness.media_staging import InvalidMedia
from kora.plugins.harness.pi.personal import PiUsageSink, pi_launch
from kora.plugins.harness.pi.personal_stream import read_pi_turn
from kora.plugins.harness.trace_capture import observing
from kora.plugins.harness.video import (
    Frame,
    VideoInput,
    extract_frames,
    video_executables,
)
from kora.plugins.harness.workspace import AgentWorkspace
from kora.plugins.vcs.git.personal import WorktreeError
from kora.protocols.attempt_trace import TRACE_VERSION
from kora.standalone.personal_repositories import PersonalRepositories
from kora.standalone.trace_capture import capture_for
from tests.plugins.harness.pi.test_coding_stream import coding_wire
from tests.plugins.harness.test_coding_media import (
    JPEG_EMPTY_SCAN,
    JPEG_FRAME,
    JPEG_HEADER_ONLY,
    SCREEN,
    WEBP_FRAME,
)

VIDEO = b"\0\0\0\x14ftypisom" + bytes(8)
CONFIG: JsonObject = {"media_mode": "frames", "media": ["inputs.item.path"]}
INPUTS: JsonObject = {"item": {"path": "private.mp4"}}


def program(root: Path, name: str, body: str) -> None:
    executable = root / name
    executable.write_text(f"#!{sys.executable}\nimport sys\n{body}\n")
    executable.chmod(0o700)


def probe_frame(
    stamp: str, parameters: str = "1280\n720\nyuv420p", *, sei: bool = False
) -> str:
    side_data = "[SIDE_DATA]\n[/SIDE_DATA]\n" if sei else ""
    return f"[FRAME]\n{stamp}\n{parameters}\n{side_data}[/FRAME]\n"


def deadline() -> float:
    return asyncio.get_running_loop().time() + 10


def frames(root: Path) -> AgentWorkspace:
    video = VideoInput("frames")
    images = video.prepare((Frame(500000, JPEG_FRAME),), root)
    return AgentWorkspace(root, images, (), "/usr/bin", False, video=video)


@pytest.mark.asyncio
async def test_measured_variable_timestamps_and_shared_bytes(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    source = root / "private.mp4"
    source.write_bytes(VIDEO)
    repos = PersonalRepositories(search_path=str(root), media_root=root)
    times = ("2.000000", "2.300000", "2.941000", "3.446500", "4.000000")
    records = "".join(probe_frame(t, sei=i == 0) for i, t in enumerate(times))
    program(
        root,
        "ffprobe",
        f"""
assert sys.argv[-1] == '0.mp4'
assert sys.argv[sys.argv.index('-of')+1] == 'default=nokey=1'
assert sys.argv[sys.argv.index('-show_entries')+1] == (
    'frame=best_effort_timestamp_time,width,height,pix_fmt:frame_side_data='
)
sys.stdout.write({records!r})
""",
    )
    program(
        root,
        "ffmpeg",
        f"""
args = sys.argv
assert args[args.index('-protocol_whitelist')+1] == 'file'
assert args[args.index('-i')+1] == '0.mp4' and '-an' in args
assert args[args.index('-reinit_filter')+1] == '0'
filter = args[args.index('-vf')+1]
assert "select='eq(n,0)+eq(n,2)+eq(n,3)+eq(n,4)'" in filter
assert '1280' in filter and '720' in filter
sys.stdout.buffer.write({JPEG_FRAME!r}*4)
""",
    )
    attempts = [root / "first", root / "second"]
    for attempt in attempts:
        attempt.mkdir()

    workspaces = [
        await repos.prepare_frames(
            repos.attachments(CONFIG, INPUTS, None, attempt),
            deadline=deadline(),
            stop=asyncio.Event(),
        )
        for attempt in attempts
    ]

    first, second = workspaces
    assert first.video
    assert second.video
    assert first.video.description == second.video.description
    assert first.video.source is None
    assert not first.media
    assert [p.read_bytes() for p in first.images] == [JPEG_FRAME] * 4
    assert set(first.images[0].parent.iterdir()) == set(first.images)
    assert source.read_bytes() == VIDEO
    assert str(root) not in first.video.description
    assert "Audio was not inspected." in first.video.description
    for index, stamp in enumerate(("0.000000", "0.941000", "1.446500", "2.000000"), 1):
        assert (
            f"Image {index} at {stamp} s SHA-256 {sha256(JPEG_FRAME).hexdigest()}"
            in first.video.description
        )


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("private.mp4", b"not a video"),
        ("private.webm", VIDEO),
        ("private.wav", b"RIFF0000WAVE"),
        ("../private.mp4", VIDEO),
    ],
)
def test_rejects_invalid_dynamic_media_before_decoding(
    tmp_path: Path, name: str, data: bytes
) -> None:
    root = tmp_path.resolve()
    (root / Path(name).name).write_bytes(data)
    repos = PersonalRepositories(media_root=root)

    with pytest.raises((InvalidMedia, WorktreeError)):
        repos.attachments(CONFIG, {"item": {"path": name}}, None, root)

    assert not (root / "media").exists()


@pytest.mark.parametrize(
    ("timestamps", "images"),
    [
        ("", JPEG_FRAME),
        ("1.000000 0.900000", JPEG_FRAME * 2),
        ("N/A", JPEG_FRAME),
        ("0.000000 0.000000", JPEG_FRAME * 2),
        ("0.000000", b""),
        ("0.000000", b"invalid"),
        ("0.000000", JPEG_FRAME * 2),
        ("0.000000 0.100000", JPEG_FRAME),
    ],
)
@pytest.mark.asyncio
async def test_incomplete_decode_is_never_downgraded(
    tmp_path: Path, timestamps: str, images: bytes
) -> None:
    path = tmp_path.resolve() / "0.mp4"
    path.write_bytes(VIDEO)
    records = "".join(probe_frame(t) for t in timestamps.split())
    program(path.parent, "ffprobe", f"sys.stdout.write({records!r})")
    program(path.parent, "ffmpeg", f"sys.stdout.buffer.write({images!r})")

    with pytest.raises(InvalidMedia):
        await extract_frames(
            path, str(path.parent), deadline=deadline(), stop=asyncio.Event()
        )

    assert not list(path.parent.glob("*.jpg"))


@pytest.mark.asyncio
async def test_probe_rejects_the_first_frame_over_the_limit(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    source = root / "0.mp4"
    source.write_bytes(VIDEO)
    record = probe_frame("{seconds}.000000")
    program(
        root,
        "ffprobe",
        f"""
for i in range(36001):
    sys.stdout.write({record!r}.format(seconds=i))
""",
    )
    program(root, "ffmpeg", "open('decoded','x')")

    with pytest.raises(InvalidMedia, match="video_timestamps"):
        await extract_frames(
            source, str(root), deadline=deadline(), stop=asyncio.Event()
        )

    assert not (root / "decoded").exists()


@pytest.mark.parametrize(
    "record",
    [
        "\n",
        "[SIDE_DATA]\n[/SIDE_DATA]\n",
        probe_frame("0.100000").replace("720\n", ""),
        probe_frame("0.100000").replace("720\n", "720\n\n"),
        probe_frame("0.100000").replace("[/FRAME]\n", ""),
        probe_frame("0.100000", sei=True).replace("[/SIDE_DATA]", "1\n[/SIDE_DATA]"),
    ],
)
@pytest.mark.asyncio
async def test_ambiguous_probe_record_stops_before_decode(
    tmp_path: Path, record: str
) -> None:
    root = tmp_path.resolve()
    source = root / "0.mp4"
    source.write_bytes(VIDEO)
    records = probe_frame("0.000000", sei=True) + record + probe_frame("0.200000")
    program(root, "ffprobe", f"sys.stdout.write({records!r})")
    program(root, "ffmpeg", "open('decoded','x')")

    with pytest.raises(InvalidMedia, match="video_timestamps"):
        await extract_frames(
            source, str(root), deadline=deadline(), stop=asyncio.Event()
        )

    assert not (root / "decoded").exists()


@pytest.mark.parametrize(
    "changed",
    [
        "640\n360\nyuv420p",
        "640\n720\nyuv420p",
        "1280\n360\nyuv420p",
        "1280\n720\nyuv444p",
    ],
)
@pytest.mark.asyncio
async def test_filter_reinitialization_cannot_relabel_frames(
    tmp_path: Path, changed: str
) -> None:
    root = tmp_path.resolve()
    source = root / "0.mp4"
    source.write_bytes(VIDEO)
    records = "".join(
        probe_frame(
            f"{i}.000000", "1280\n720\nyuv420p" if i < 4 else changed, sei=i == 0
        )
        for i in range(8)
    )
    program(root, "ffprobe", f"sys.stdout.write({records!r})")
    program(
        root,
        "ffmpeg",
        f"open('decoded','x')\nsys.stdout.buffer.write({JPEG_FRAME!r}*4)",
    )

    with pytest.raises(InvalidMedia, match="video_parameters"):
        await extract_frames(
            source, str(root), deadline=deadline(), stop=asyncio.Event()
        )

    assert not (root / "decoded").exists()


@pytest.mark.parametrize("data", [JPEG_HEADER_ONLY, JPEG_EMPTY_SCAN])
def test_frame_needs_image_payload_before_staging(tmp_path: Path, data: bytes) -> None:
    video = VideoInput("frames")

    with pytest.raises(InvalidImage):
        video.prepare((Frame(0, data),), tmp_path)

    assert not list(tmp_path.iterdir())
    assert not video.hashes
    assert not video.description
    assert not video.delivered


@pytest.mark.parametrize(
    ("suffix", "data"),
    [
        (".webp", WEBP_FRAME + bytes(10)),
        (
            ".webp",
            WEBP_FRAME.replace(b"VP8X", b"VP8 ")
            + bytes.fromhex("0000009d012a01000100"),
        ),
        (".png", SCREEN.read_bytes()[:33] + SCREEN.read_bytes()[-12:]),
    ],
)
def test_native_frame_needs_image_payload(
    tmp_path: Path, suffix: str, data: bytes
) -> None:
    video = VideoInput("native", "video-understanding")

    with pytest.raises(InvalidImage):
        video.prepare((Frame(0, data, suffix),), tmp_path)

    assert not list(tmp_path.iterdir())
    assert not video.hashes


@pytest.mark.parametrize(
    ("suffix", "data"),
    [
        (".png", SCREEN.read_bytes()),
        (
            ".webp",
            bytes.fromhex(
                "524946462600000057454250565038201a0000003001009d012a02000200"
                "02003425a400037000fef6bdcf3c2000"
            ),
        ),
        (
            ".webp",
            bytes.fromhex(
                "5249464638000000574542505650384c2c0000002f014000001f40906d1b"
                "da76a21364db86b65de804d9b6a16d37fafcc7ffaa6db60199b46da8edae"
                "45f43f3e"
            ),
        ),
    ],
    ids=["png", "webp", "lossless-webp"],
)
def test_native_stages_png_and_webp_frames(
    tmp_path: Path, suffix: str, data: bytes
) -> None:
    video = VideoInput("native", "video-understanding")

    (image,) = video.prepare((Frame(0, data, suffix),), tmp_path)

    assert image.read_bytes() == data
    assert video.hashes == (sha256(data).digest(),)


def test_sum_of_frames_is_bounded_before_writing(tmp_path: Path) -> None:
    data = JPEG_FRAME[:-2] + bytes(MAX_IMAGE_BYTES // 2) + JPEG_FRAME[-2:]
    video = VideoInput("frames")

    with pytest.raises(InvalidMedia, match="video_frame_budget"):
        video.prepare((Frame(0, data), Frame(1, data)), tmp_path)

    assert not list(tmp_path.iterdir())
    assert not video.hashes


@pytest.mark.asyncio
async def test_service_path_is_required_and_stop_prevents_launch(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    source = root / "0.mp4"
    source.write_bytes(VIDEO)
    stop = asyncio.Event()
    stop.set()
    program(root, "ffmpeg", "open('started','x')")

    with pytest.raises(InvalidMedia, match="video_decoder_missing"):
        video_executables(str(root))
    program(root, "ffprobe", "open('started','x')")
    with pytest.raises(InvalidMedia, match="video_stopped"):
        await extract_frames(source, str(root), deadline=deadline(), stop=stop)

    assert not (root / "started").exists()


def test_claude_sends_jpeg_and_refuses_substituted_bytes(tmp_path: Path) -> None:
    space = frames(tmp_path.resolve())
    assert space.video

    request = json.loads(claude_input(space.video.description, space))
    image = space.images[0]
    image.unlink()
    image.write_bytes(JPEG_FRAME.replace(b"JFIF", b"JFI2"))
    with pytest.raises(PersonalTurnError) as failure:
        claude_input("test", space)

    assert failure.value.stage is TurnStage.MEDIA_DELIVERY
    text, attachment = request["message"]["content"]
    assert text["text"] == space.video.description
    assert attachment == {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": "image/jpeg",
            "data": base64.b64encode(JPEG_FRAME).decode(),
        },
    }
    assert str(tmp_path) not in str(request)


@pytest.mark.asyncio
async def test_pi_checks_image_echo_against_actual_bytes(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    (root / "auth.json").write_text("{}")
    (root / "auth.json").chmod(0o600)
    space = frames(root)
    assert space.video
    prompt = "Inspect this clip.\n\n" + space.video.description
    bad = coding_wire(prompt=prompt).replace(b"image/png", b"image/jpeg")
    good = bad.replace(b"YQ==", base64.b64encode(JPEG_FRAME))
    capture = capture_for(TRACE_VERSION, "pi", team=False)
    assert capture is not None

    def stream(payload: bytes) -> asyncio.StreamReader:
        reader = asyncio.StreamReader()
        reader.feed_data(payload)
        reader.feed_eof()
        return reader

    launch = pi_launch(Path(sys.executable), root, root, space)
    with pytest.raises(PersonalTurnError) as substituted:
        await read_pi_turn(stream(bad), PiUsageSink(), images=1, video=space.video)
    with pytest.raises(PersonalTurnError) as missing:
        await read_pi_turn(
            stream(coding_wire(image=False, prompt=prompt)),
            PiUsageSink(),
            images=1,
            video=space.video,
        )
    with observing(capture):
        result = await read_pi_turn(
            stream(good), PiUsageSink(), images=1, video=space.video
        )
    trace = capture.finish()

    assert launch.argv[-1] == f"@{space.images[0]}"
    assert substituted.value.stage is missing.value.stage is TurnStage.MEDIA_DELIVERY
    assert result.output is not None
    assert space.video.delivered
    assert trace is not None
    assert [turn.text for turn in trace.turns if turn.role == "user"] == [
        space.video.description
    ]


@pytest.mark.parametrize("fault", ["missing", "time", "hash", "message_end"])
@pytest.mark.asyncio
async def test_pi_rejects_correct_image_without_confirmed_labels(
    tmp_path: Path, fault: str
) -> None:
    space = frames(tmp_path.resolve())
    assert space.video
    description = space.video.description
    prompt = {
        "missing": "private",
        "time": description.replace("0.500000", "0.600000"),
        "hash": description.replace(sha256(JPEG_FRAME).hexdigest(), "0" * 64),
        "message_end": description,
    }[fault]
    wire = coding_wire(prompt=prompt).replace(b"image/png", b"image/jpeg")
    if fault == "message_end":
        wire = wire.replace(b"0.500000", b"0.600000").replace(
            b"0.600000", b"0.500000", 1
        )
    reader = asyncio.StreamReader()
    reader.feed_data(wire.replace(b"YQ==", base64.b64encode(JPEG_FRAME)))
    reader.feed_eof()
    capture = capture_for(TRACE_VERSION, "pi", team=False)
    assert capture is not None

    with observing(capture), pytest.raises(PersonalTurnError) as refused:
        await read_pi_turn(reader, PiUsageSink(), images=1, video=space.video)
    trace = capture.finish()

    assert refused.value.stage is TurnStage.MEDIA_DELIVERY
    assert not space.video.delivered
    assert trace is None or not any(turn.role == "user" for turn in trace.turns)


def test_absolute_source_path_in_prompt_is_refused(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    source = root / "private.mp4"
    source.write_bytes(VIDEO)
    repos = PersonalRepositories(media_root=root)

    with pytest.raises(WorktreeError):
        repos.attachments(CONFIG, INPUTS, None, root, prompt=f"Other field {source}")

    assert not (root / "media").exists()
