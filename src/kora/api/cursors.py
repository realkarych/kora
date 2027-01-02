import base64

from kora.models.errors import WireRecord


class EncodedCursor(WireRecord):
    def encode(self) -> str:
        return (
            base64.urlsafe_b64encode(self.model_dump_json().encode())
            .rstrip(b"=")
            .decode("ascii")
        )


def decode_cursor_bytes(cursor: str) -> bytes:
    return base64.b64decode(
        cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True
    )
