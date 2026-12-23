import json
import os

import pytest

from kora.conformance.capture import CaptureOverflow, Pipe
from tests.team_authorization.evaluation_stand import SUITE, check_diagnostics


def test_drain_keeps_partial_utf8_and_rejects_fixture_data() -> None:
    pipe = Pipe.open(max_bytes=256)
    record = json.dumps({"message": SUITE.cases[0].params.message}).encode()
    tail = '{"text":"é"}'.encode()
    pipe.reader.start(chunk=1)
    try:
        os.write(pipe.write_end, record + b"\n" + tail[:-3])
    finally:
        pipe.release()

    batch = pipe.reader.drain_records()
    with pytest.raises(AssertionError):
        check_diagnostics(batch)

    assert pipe.reader.data == tail[:-3]
    assert pipe.reader.drain_records() == []


def test_drain_never_clears_an_overflow() -> None:
    pipe = Pipe.open(max_bytes=4)
    pipe.reader.start()
    try:
        os.write(pipe.write_end, b"{}\n{}\n")
    finally:
        pipe.release()

    with pytest.raises(CaptureOverflow):
        pipe.reader.drain_records()

    assert pipe.reader.discarded == 2


def test_invalid_batch_is_not_discarded() -> None:
    data = b'{"valid":true}\n[]\n'
    pipe = Pipe.open()
    pipe.reader.start()
    try:
        os.write(pipe.write_end, data)
    finally:
        pipe.release()

    with pytest.raises(ValueError, match="Expected a diagnostic object"):
        pipe.reader.drain_records()

    assert pipe.reader.data == data
