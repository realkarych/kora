import os
import signal
import struct
import sys
from typing import Never


def write(data: bytes) -> None:
    rest = memoryview(data)
    while rest:
        rest = rest[os.write(1, rest) :]


def stall() -> Never:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.write(int(sys.argv[3]), b"!")
    while True:
        signal.pause()


def check_request(mode: str) -> None:
    raw = sys.stdin.buffer.read(321 * 1024 + 1)
    if mode == "maximum":
        template = "😀".encode() * 16384
        prefix = b'{"inputs":{},"params":{"a":"'
        suffix = b'"}}'
        body = prefix + b"a" * (262144 - len(prefix + suffix)) + suffix
    elif mode == "structure":
        template = b""
        body = (
            b'{"inputs":{},"params":{"a":'
            + b"[" * 30
            + b"0," * 8159
            + b"0"
            + b"]" * 30
            + b"}}"
        )
    else:
        template = "☃ {{ params.z }}".encode()
        body = (
            '{"inputs":{},"params":{"z":"привет","a":[null,false,true,0,-0.0,1.0,'
            '{"b":"\\u0000\\n\\"\\\\","a":""}]}}'
        ).encode()
    payload = len(template).to_bytes(4, "big") + template + body
    if raw != len(payload).to_bytes(4, "big") + payload:
        raise SystemExit(67)


def main(mode: str, nonce: bytes) -> int:
    if mode.startswith("observing-"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if mode == "no-start":
        return 0
    if mode == "early":
        write(b"early")
    signal.raise_signal(signal.SIGSTOP)
    if mode == "blocked-input":
        stall()
    check_request(mode)
    if mode == "no-result":
        return 0
    if mode == "premature":
        write(b"premature")
    signal.raise_signal(signal.SIGSTOP)
    if mode == "blocked-output":
        stall()
    text = "private output ❄".encode()
    if mode == "maximum":
        text = b"a" * 262144
    if mode == "structure":
        text = b""
    if mode == "unicode":
        text += b"\x80"
    header = bytearray(
        struct.pack(
            "!BBB32s32sI6QI",
            1,
            1,
            0,
            nonce,
            b"p" * 32,
            os.sysconf("SC_PAGESIZE"),
            0,
            0,
            0,
            0,
            0,
            0,
            len(text),
        )
    )
    if mode.startswith("change-"):
        header[int(mode.removeprefix("change-"))] ^= 1
    count = len(header) + len(text)
    if mode == "oversize":
        count = len(header) + 262145
    if mode == "short":
        count = len(header) - 1
    write(count.to_bytes(4, "big"))
    if mode in {"short", "oversize"}:
        signal.pause()
    write(bytes(header))
    write(text[:-1] if mode == "truncated" else text)
    if mode == "trailing":
        write(b"!")
        signal.pause()
    if mode == "blocked-eof":
        stall()
    if mode == "blocked-exit":
        os.close(1)
        stall()
    return 70 if mode == "nonzero" else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1], bytes.fromhex(sys.argv[2])))
