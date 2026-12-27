from typing import Literal

MAX_IMAGE_BYTES = 1_048_576
SKILL_BYTES = 262144
ImageType = Literal["image/png", "image/jpeg", "image/webp"]


class InvalidImage(ValueError):
    pass


def _jpeg_size(data: bytes) -> tuple[int, int]:
    offset = 2
    while offset + 9 < len(data) and data[offset] == 255:
        marker = data[offset + 1]
        if marker == 255:
            offset += 1
            continue
        length = int.from_bytes(data[offset + 2 : offset + 4])
        if length < 2 or offset + length + 2 > len(data) or marker == 218:
            break
        if marker in (192, 193, 194) and length >= 11:
            return (
                int.from_bytes(data[offset + 7 : offset + 9]),
                int.from_bytes(data[offset + 5 : offset + 7]),
            )
        offset += length + 2
    raise InvalidImage()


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
