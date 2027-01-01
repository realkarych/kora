import re
from typing import Literal

_JPEG_MARKER = re.compile(rb"\xff(?!\x00)\xff*[^\xff]")
MAX_IMAGE_BYTES = 1_048_576
SKILL_BYTES = 262144
ImageType = Literal["image/png", "image/jpeg", "image/webp"]


class InvalidImage(ValueError):
    pass


def _jpeg_scan_end(data: bytes, start: int) -> int:
    for marker in _JPEG_MARKER.finditer(data, start):
        if marker.start() == start:
            break
        if not 0xD0 <= data[marker.end() - 1] <= 0xD7:
            return marker.end() - 2
        start = marker.end()
    raise InvalidImage()


def _jpeg_size(data: bytes) -> tuple[int, int]:
    size = None
    scanned = False
    offset = 2
    while offset < len(data) - 2 and data[offset] == 0xFF:
        marker = data[offset + 1]
        if marker == 0xFF:
            offset += 1
            continue
        if marker == 0 or 0xD0 <= marker <= 0xD9:
            raise InvalidImage()
        length = int.from_bytes(data[offset + 2 : offset + 4])
        end = offset + length + 2
        if length < 2 or end > len(data) - 2:
            raise InvalidImage()
        if marker in (0xC0, 0xC1, 0xC2):
            if size is not None or length < 11 or length != 8 + 3 * data[offset + 9]:
                raise InvalidImage()
            size = (
                int.from_bytes(data[offset + 7 : offset + 9]),
                int.from_bytes(data[offset + 5 : offset + 7]),
            )
        elif marker == 0xDA:
            if size is None or length < 8 or length != 6 + 2 * data[offset + 4]:
                raise InvalidImage()
            end = _jpeg_scan_end(data, end)
            scanned = True
        offset = end
    if size is None or not scanned or offset != len(data) - 2:
        raise InvalidImage()
    return size


def _webp_size(data: bytes) -> tuple[int, int]:
    if int.from_bytes(data[4:8], "little") != len(data) - 8:
        raise InvalidImage()
    match data[12:16]:
        case b"VP8X" if not data[20] & 2:
            return (
                int.from_bytes(data[24:27], "little") + 1,
                int.from_bytes(data[27:30], "little") + 1,
            )
        case b"VP8 " if data[23:26] == b"\x9d\x01\x2a":
            return (
                int.from_bytes(data[26:28], "little") & 0x3FFF,
                int.from_bytes(data[28:30], "little") & 0x3FFF,
            )
        case b"VP8L" if data[20] == 47:
            packed = int.from_bytes(data[21:25], "little")
            return (packed & 0x3FFF) + 1, ((packed >> 14) & 0x3FFF) + 1
        case _:
            raise InvalidImage()


def _media_type(data: bytes) -> ImageType:
    if not 30 <= len(data) <= MAX_IMAGE_BYTES:
        raise InvalidImage()
    media: ImageType
    if data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR") and data.endswith(
        b"\x00\x00\x00\x00IEND\xaeB\x60\x82"
    ):
        media = "image/png"
        width, height = int.from_bytes(data[16:20]), int.from_bytes(data[20:24])
    elif data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
        media = "image/jpeg"
        width, height = _jpeg_size(data)
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        media = "image/webp"
        width, height = _webp_size(data)
    else:
        raise InvalidImage()
    if not 1 <= width <= 8192 or not 1 <= height <= 8192 or width * height > 16_777_216:
        raise InvalidImage()
    return media


def check_image(name: str, data: bytes) -> ImageType:
    _, dot, suffix = name.rpartition(".")
    if not dot:
        raise InvalidImage()
    extension = suffix.lower()
    if extension == "jpg":
        extension = "jpeg"
    media = _media_type(data)
    if media != "image/" + extension:
        raise InvalidImage()
    return media


def check_video_frame(name: str, data: bytes) -> None:
    media = check_image(name, data)
    if media == "image/jpeg":
        return
    if media == "image/png":
        offset = 33
        while offset + 12 <= len(data) - 12:
            length = int.from_bytes(data[offset : offset + 4])
            end = offset + 12 + length
            if end > len(data) - 12:
                break
            if data[offset + 4 : offset + 8] == b"IDAT" and length:
                return
            offset = end
    else:
        offset = 12
        while offset + 8 <= len(data):
            kind = data[offset : offset + 4]
            length = int.from_bytes(data[offset + 4 : offset + 8], "little")
            offset += 8 + length + length % 2
            if offset > len(data):
                break
            if (kind == b"VP8 " and length > 10) or (kind == b"VP8L" and length > 5):
                return
    raise InvalidImage()
