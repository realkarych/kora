import pytest

from kora.plugins.harness.coding_media import MAX_IMAGE_BYTES, InvalidImage, check_image
from tests.plugins.vcs.test_personal_worktree import SCREEN

JPEG_FRAME = bytes.fromhex(
    "ffd8ffe000104a46494600010100000100010000ffdb0043000806060706050807070709"
    "09080a0c140d0c0b0b0c1912130f141d1a1f1e1d1a1c1c20242e2720222c231c1c283729"
    "2c30313434341f27393d38323c2e333432ffc0000b080008000801011100ffc400140001"
    "00000000000000000000000000000007ffc4001710000301000000000000000000000000"
    "0000020562ffda0008010100003f001e48f93fffd9"
)
JPEG_PROGRESSIVE = bytes.fromhex(
    "ffd8ffe000104a46494600010100000100010000ffdb0043000806060706050807070709"
    "09080a0c140d0c0b0b0c1912130f141d1a1f1e1d1a1c1c20242e2720222c231c1c283729"
    "2c30313434341f27393d38323c2e333432ffc2000b080008000801011100ffc400140001"
    "00000000000000000000000000000006ffda00080101000000011dffc400151001010000"
    "0000000000000000000000000013ffda00080101000105028bffc4001410010000000000"
    "0000000000000000000000ffda0008010100063f027fffc4001610000300000000000000"
    "00000000000000000161ffda0008010100013f21507fffda0008010100000010ff00ffc4"
    "0014100100000000000000000000000000000000ffda0008010100013f104fffd9"
)
JPEG_RESTART = bytes.fromhex(
    "ffd8ffe000104a46494600010100000100010000ffdb0043000806060706050807070709"
    "09080a0c140d0c0b0b0c1912130f141d1a1f1e1d1a1c1c20242e2720222c231c1c283729"
    "2c30313434341f27393d38323c2e333432ffc0000b080008001001011100ffc400150001"
    "0100000000000000000000000000000607ffc40018100002030000000000000000000000"
    "000000020663a1ffdd00040001ffda0008010100003f009d243abc3fffd00490eaf0ffd9"
)
JPEG_HEADER_ONLY = bytes.fromhex(
    "ffd8 ffe0 0010 4a46494600010100000100010000 ffc0 000b 08 0010 0008 01 011100 ffd9"
)
JPEG_EMPTY_SCAN = JPEG_FRAME[: JPEG_FRAME.index(b"\xff\xda") + 10] + b"\xff\xd9"
WEBP_FRAME = bytes.fromhex("52494646 16000000 57454250 56503858 0a000000")


@pytest.mark.parametrize(
    ("name", "data", "mime"),
    [
        ("scan.jpg", JPEG_FRAME, "image/jpeg"),
        ("scan.JPEG", JPEG_PROGRESSIVE, "image/jpeg"),
        ("icon.webp", WEBP_FRAME + bytes(10), "image/webp"),
        (
            "icon.WEBP",
            WEBP_FRAME.replace(b"VP8X", b"VP8 ")
            + bytes.fromhex("0000009d012a01000100"),
            "image/webp",
        ),
        (
            "icon.webp",
            WEBP_FRAME.replace(b"VP8X", b"VP8L") + b"\x2f" + bytes(9),
            "image/webp",
        ),
    ],
)
def test_accepts_matching_still_image_headers(
    name: str, data: bytes, mime: str
) -> None:
    path = "assets/" + name

    result = check_image(path, data)

    assert result == mime


@pytest.mark.parametrize("fill", [b"", b"\xff", b"\xff\xff"])
def test_jpeg_restart_allows_marker_fill_bytes(fill: bytes) -> None:
    before, after = JPEG_RESTART.split(b"\xff\xd0")
    data = before + fill + b"\xff\xd0" + after

    result = check_image("restart.jpg", data)

    assert result == "image/jpeg"


@pytest.mark.parametrize(
    "data",
    [
        JPEG_EMPTY_SCAN[:-2] + b"\xff\xff\xd9",
        JPEG_EMPTY_SCAN[:-2] + b"\xff\xff\xd0\x01\xff\xd9",
        JPEG_RESTART.split(b"\xff\xd0")[0] + b"\xff\xff\xd0\xff\xd9",
        JPEG_RESTART.replace(b"\xff\xd0", b"\xff\xff\xd0\xff\xd1"),
        JPEG_RESTART.replace(b"\xff\xd0", b"\xff\xff\x00"),
        JPEG_FRAME[:2] + b"\xff\xd0\x00\x02" + JPEG_FRAME[2:],
    ],
)
def test_refuses_empty_intervals_and_invalid_restart_markers(data: bytes) -> None:
    name = "restart.jpg"

    with pytest.raises(InvalidImage) as caught:
        check_image(name, data)

    assert str(caught.value) == ""


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("scan.webp", JPEG_FRAME),
        ("jpg", JPEG_FRAME),
        ("scan.jpg", JPEG_FRAME[:-1]),
        ("scan.jpg", JPEG_HEADER_ONLY),
        ("scan.jpg", JPEG_EMPTY_SCAN),
        ("scan.jpg", JPEG_EMPTY_SCAN[:-2] + b"\xff\xd0\xff\xd9"),
        ("scan.jpg", JPEG_PROGRESSIVE[:-3] + b"\xff\xd9"),
        ("scan.jpg", JPEG_FRAME.replace(b"\xff\xda\x00\x08", b"\xff\xda\x00\x04")),
        ("scan.jpg", JPEG_FRAME.replace(b"\xff\xc0", b"\xff\xda")),
        ("scan.jpg", JPEG_FRAME.replace(b"\x00\x0b", b"\xff\xff")),
        ("icon.webp", WEBP_FRAME + b"\x02" + bytes(9)),
        ("icon.webp", WEBP_FRAME + bytes(12)),
        ("icon.webp", WEBP_FRAME + bytes(4) + b"\xff\xff\xff" + bytes(3)),
        ("icon.webp", WEBP_FRAME.replace(b"VP8X", b"VP8L") + bytes(10)),
        ("icon.webp", WEBP_FRAME.replace(b"VP8X", b"VP8 ") + bytes(10)),
    ],
)
def test_rejects_mismatches_truncation_and_animated_webp(
    name: str, data: bytes
) -> None:
    path = "assets/" + name

    with pytest.raises(InvalidImage) as caught:
        check_image(path, data)

    assert str(caught.value) == ""


@pytest.mark.parametrize(
    ("width", "height"), [(0, 1), (8193, 1), (1, 8193), (4096, 4097)]
)
def test_refuses_invalid_or_excessive_dimensions(width: int, height: int) -> None:
    original = SCREEN.read_bytes()
    data = original[:16] + width.to_bytes(4) + height.to_bytes(4) + original[24:]

    with pytest.raises(InvalidImage) as caught:
        check_image("screen.png", data)

    assert str(caught.value) == ""


def test_limits_image_size_even_when_the_header_matches() -> None:
    original = SCREEN.read_bytes()
    oversized = (
        original[:-12] + bytes(MAX_IMAGE_BYTES + 1 - len(original)) + original[-12:]
    )

    result = check_image("screen.png", original)
    with pytest.raises(InvalidImage) as caught:
        check_image("screen.png", oversized)

    assert result == "image/png"
    assert str(caught.value) == ""
