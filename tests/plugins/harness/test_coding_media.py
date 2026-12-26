import pytest

from kora.plugins.harness.coding_media import MAX_IMAGE_BYTES, InvalidImage, check_image
from tests.plugins.vcs.test_personal_worktree import SCREEN

JPEG_FRAME = bytes.fromhex(
    "ffd8 ffe0 0010 4a46494600010100000100010000 ffc0 000b 08 0010 0008 01 011100 ffd9"
)
WEBP_FRAME = bytes.fromhex("52494646 16000000 57454250 56503858 0a000000")


@pytest.mark.parametrize(
    ("name", "data", "mime"),
    [
        ("scan.jpg", JPEG_FRAME, "image/jpeg"),
        ("scan.JPEG", JPEG_FRAME.replace(b"\xff\xc0", b"\xff\xc2"), "image/jpeg"),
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


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("scan.webp", JPEG_FRAME),
        ("jpg", JPEG_FRAME),
        ("scan.jpg", JPEG_FRAME[:-1]),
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
