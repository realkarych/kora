import asyncio
from pathlib import Path

import pytest

from kora.client import ClientError, Failure, KoraClient
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    MCP_CREDENTIAL_VARIABLE,
    read_client_settings,
)
from kora.conformance.capture import Capture
from kora.ir.json import JsonObject
from kora.models.run_review import Assessment, ReviewCommand, ReviewEntry, ReviewReceipt
from tests.api.support import api_capture
from tests.client.support import CREDENTIAL, Reader, Writer, peer, tls_pair
from tests.db.seed import START
from tests.support.review_deadlines import ReviewLoop

__all__ = ["api_capture"]

RUN = "run_" + "1" * 26
CHECK: JsonObject = {"action": "assess", "task_id": "T1", "expected": "inspect_test"}


@pytest.mark.parametrize(
    "credential", [CLI_CREDENTIAL_VARIABLE, MCP_CREDENTIAL_VARIABLE]
)
@pytest.mark.parametrize(
    ("operation", "tls", "requested", "seconds"),
    [
        (None, False, None, 15),
        (None, True, None, 15),
        ({"action": "stop", "benchmark_key": "run"}, False, None, 15),
        ({"action": "stop", "benchmark_key": "run"}, True, None, 15),
        (CHECK | {"judge": False}, False, None, 15),
        (CHECK | {"judge": False}, True, None, 15),
        (CHECK | {"judge": True}, False, None, 40),
        (CHECK | {"judge_revision": "f" * 64}, False, None, 40),
        (CHECK, False, None, 40),
        (CHECK, True, None, 40),
        (CHECK | {"judge": True}, True, None, 40),
        (CHECK, False, 1, 1),
        (CHECK, False, 15, 15),
        (CHECK, True, 15, 15),
        (CHECK, False, 24, 24),
        (CHECK, False, 60, 60),
        (CHECK, True, 60, 60),
        (None, False, 60, 60),
    ],
)
def test_review_deadlines(
    api_capture: Capture,
    credential: str,
    operation: JsonObject | None,
    tls: bool,
    requested: int | None,
    seconds: int,
) -> None:
    loop = ReviewLoop()
    command = (
        ReviewCommand.model_validate({"key": "test", "operation": operation})
        if operation
        else None
    )
    requests: list[bytes] = []

    async def close(reader: Reader, writer: Writer) -> None:
        requests.append(await reader.read(1))

    async def exercise() -> None:
        async with peer(close) as origin:
            url = origin.url.replace("http:", "https:") if tls else origin.url
            settings = read_client_settings(
                {"KORA_URL": url, credential: CREDENTIAL}, credential
            )
            async with (
                settings.client(api_capture.diagnostics)
                if requested is None
                else KoraClient(url, CREDENTIAL, request_timeout=requested)
            ) as client:
                call = (
                    client.review_run("default", RUN, command)
                    if command
                    else client.get_run_review("default", RUN)
                )
                loop.deadlines.clear()
                before = loop.time()

                with pytest.raises(ClientError):
                    await call

                assert before + seconds <= loop.deadlines[0] <= loop.time() + seconds

    with asyncio.Runner(loop_factory=lambda: loop) as runner:
        runner.run(exercise())

    assert len(requests) == 1


def test_remote_https_review_keeps_15_second_deadline(
    tmp_path: Path, api_capture: Capture
) -> None:
    context, authority = tls_pair(tmp_path, include_localhost=True)
    command = ReviewCommand.model_validate(
        {"key": "remote-check", "operation": CHECK | {"judge": True}}
    )
    requests: list[bytes] = []
    loop = ReviewLoop()

    async def close(reader: Reader, writer: Writer) -> None:
        requests.append(await reader.read(1))

    async def exercise() -> None:
        async with peer(close, context=context) as origin:
            settings = read_client_settings(
                {
                    "KORA_URL": origin.origin("localhost"),
                    "KORA_CA_BUNDLE": str(authority),
                    CLI_CREDENTIAL_VARIABLE: CREDENTIAL,
                },
                CLI_CREDENTIAL_VARIABLE,
            )
            async with settings.client(api_capture.diagnostics) as client:
                loop.deadlines.clear()
                before = loop.time()

                with pytest.raises(ClientError):
                    await client.review_run("default", RUN, command)

                assert before + 15 <= loop.deadlines[0] <= loop.time() + 15

    with asyncio.Runner(loop_factory=lambda: loop) as runner:
        runner.run(exercise())

    assert len(requests) == 1


@pytest.mark.parametrize(
    "credential", [CLI_CREDENTIAL_VARIABLE, MCP_CREDENTIAL_VARIABLE]
)
def test_delayed_loopback_tls_assessment_completes_within_40_second_budget(
    tmp_path: Path, api_capture: Capture, credential: str
) -> None:
    context, authority = tls_pair(tmp_path)
    command = ReviewCommand.model_validate(
        {"key": "tls-delayed", "operation": CHECK | {"judge": True}}
    )
    expected = ReviewReceipt(
        run_id=RUN,
        key="tls-delayed",
        entry=ReviewEntry(
            key="tls-delayed",
            run_id=RUN,
            version_id="gv_" + "1" * 26,
            action="assess",
            at=START,
            actor_digest="a" * 64,
            expires_at=None,
            sources=(RUN,),
            assessment=Assessment(
                task_id="T1",
                checker="ci_decision.v1",
                check="pass",
                reason=None,
                step="triage",
                attempt_id="att_" + "1" * 26,
                evidence="a" * 64,
                judge="supports",
                rubric="ci_quote.v1",
                needs_human_review=True,
            ),
        ),
    )
    body = expected.model_dump_json().encode()
    received: list[bytes] = []
    loop = ReviewLoop()

    async def delayed_reply(reader: Reader, writer: Writer) -> None:
        headers = await reader.readuntil(b"\r\n\r\n")
        length = 0
        for line in headers.decode("latin-1").splitlines():
            if line.lower().startswith("content-length:"):
                length = int(line.split(":", 1)[1].strip())
        if length:
            received.append(await reader.readexactly(length))
        loop.advance += 20
        await asyncio.sleep(0)
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: application/json\r\n"
            b"Cache-Control: no-store\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        await writer.drain()

    async def exercise() -> tuple[ReviewReceipt, Failure]:
        async with peer(delayed_reply, context=context) as origin:
            settings = read_client_settings(
                {
                    "KORA_URL": origin.url,
                    "KORA_CA_BUNDLE": str(authority),
                    credential: CREDENTIAL,
                },
                credential,
            )
            async with settings.client(api_capture.diagnostics) as client:
                accepted = (await client.review_run("default", RUN, command)).response
                assert isinstance(accepted, ReviewReceipt)
            async with KoraClient(
                origin.url,
                CREDENTIAL,
                ca_bundle=authority,
                request_timeout=15,
                diagnostics=api_capture.diagnostics,
            ) as capped:
                with pytest.raises(ClientError) as refused:
                    await capped.review_run("default", RUN, command)
            return accepted, refused.value.reason

    with asyncio.Runner(loop_factory=lambda: loop) as runner:
        receipt, reason = runner.run(exercise())

    assert receipt == expected
    assert reason is Failure.DEADLINE
    assert len(received) == 2
