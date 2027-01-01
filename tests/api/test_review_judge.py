from dataclasses import dataclass, field, replace
from ipaddress import IPv4Address
from pathlib import Path

import httpx
import pytest

from kora.api.review_judge import (
    JudgeReply,
    RemoteJudge,
    configured_judge,
    judge_timeout,
)
from kora.ir.agent_workspace import PersonalHarness
from kora.standalone.personal_judge import PersonalJudge, personal_judge
from tests.engine.test_judge import judge
from tests.engine.test_judge import request as judge_request

CONFIG = {
    "KORA_REVIEW_JUDGE_URL": "https://judge.example:8443/review",
    "KORA_REVIEW_JUDGE_MODEL": "test",
    "KORA_REVIEW_JUDGE_TOKEN": "private-canary",
}
PRIVATE = (
    "127.0.0.1",
    "127.1.2.3",
    str(IPv4Address(0)),
    "10.0.0.1",
    "172.16.1.2",
    "172.31.255.255",
    "192.168.1.1",
    "169.254.169.254",
    "100.64.0.1",
    "224.0.0.1",
    "::",
    "::1",
    "fe80::1",
    "fc00::1",
    "fd00::1",
    "::ffff:127.0.0.1",
    "ff02::1",
)


@dataclass
class Bridge(httpx.AsyncBaseTransport):
    headers: dict[str, str]
    calls: list[httpx.Request] = field(default_factory=list[httpx.Request])
    inputs: int = 10
    outputs: int = 5

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        packet = judge_request()
        reply = JudgeReply(
            request_digest=packet.digest,
            verdict=judge(packet, "supports").verdict,
            input_tokens=self.inputs,
            output_tokens=self.outputs,
            cost_microusd=12,
        )
        return httpx.Response(
            200,
            headers=self.headers,
            stream=httpx.ByteStream(reply.model_dump_json().encode()),
        )


def remote(bridge: Bridge, addresses: tuple[str, ...]) -> RemoteJudge:
    async def resolve(host: str, port: int) -> tuple[str, ...]:
        assert (host, port) == ("judge.example", 8443)
        return addresses

    configured = configured_judge(CONFIG)
    assert configured is not None
    return replace(configured, resolve=resolve, transport=bridge)


@pytest.mark.parametrize(
    "suffix",
    [
        "localhost",
        "LOCALHOST.",
        "sub.localhost",
        "127.1",
        "2130706433",
        "0x7f000001",
        "judge.example:0",
        "judge.example:65536",
        "judge.example:bad",
        "judge.example:",
        "judge.example?",
        "judge.example/#",
        "judge.example/ ",
        "judge.example/\\path",
        "judge.example/\n",
        "judge.example/é",
        "judge.example/" + "a" * 2048,
        "[fe80::1%25lo0]",
        "[invalid",
        "user:private@judge.example",
    ],
)
def test_judge_rejects_ambiguous_or_local_destinations(suffix: str) -> None:
    environment = CONFIG | {"KORA_REVIEW_JUDGE_URL": "https://" + suffix}

    with pytest.raises(ValueError, match="incomplete judge configuration") as refused:
        configured_judge(environment)

    assert suffix not in str(refused.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("address", PRIVATE)
async def test_private_literals_and_mixed_dns_never_receive_a_bearer(
    address: str,
) -> None:
    host = "[" + address + "]" if ":" in address else address
    bridge = Bridge({"Content-Type": "application/json"})
    provider = remote(bridge, ("8.8.8.8", address))

    with pytest.raises(ValueError, match="incomplete judge configuration"):
        configured_judge(CONFIG | {"KORA_REVIEW_JUDGE_URL": "https://" + host})
    with pytest.raises(OSError, match="judge host unavailable"):
        await provider.evaluate(judge_request())

    assert not bridge.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("address", ["8.8.8.8", "2606:4700:4700::1111"])
async def test_judge_pins_the_checked_address_and_retains_the_https_identity(
    address: str,
) -> None:
    bridge = Bridge(
        {
            "Content-Type": "application/json; charset=utf-8",
            "Content-Encoding": "identity",
        }
    )
    provider = remote(bridge, (address,))
    packet = judge_request()

    result = await provider.evaluate(packet)

    assert result.request_digest == packet.digest
    assert len(bridge.calls) == 1
    outgoing = bridge.calls[0]
    assert outgoing.url.scheme == "https"
    assert outgoing.url.host == address
    assert outgoing.url.port == 8443
    assert outgoing.url.path == "/review"
    assert outgoing.extensions["sni_hostname"] == "judge.example"
    assert outgoing.headers["host"] == "judge.example:8443"
    assert outgoing.headers["authorization"] == "Bearer private-canary"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"content-type": "text/html"},
        {"content-type": "application/json", "content-encoding": "gzip"},
    ],
)
async def test_judge_rejects_non_json_or_encoded_replies(
    headers: dict[str, str],
) -> None:
    bridge = Bridge(headers)
    provider = remote(bridge, ("8.8.8.8",))

    with pytest.raises(ValueError, match="invalid judge response headers"):
        await provider.evaluate(judge_request())

    assert len(bridge.calls) == 1


@pytest.mark.parametrize("name", ["codex", "pi", "claude"])
def test_personal_judge_uses_only_the_selected_client_when_enabled(
    name: PersonalHarness, tmp_path: Path
) -> None:
    executable = tmp_path / name
    environment = {"KORA_PERSONAL_JUDGE": "1"}

    disabled = personal_judge({}, name, executable, "/usr/bin")
    enabled = personal_judge(environment, name, executable, "/usr/bin")

    assert disabled is None
    assert judge_timeout(disabled) == 3
    assert isinstance(enabled, PersonalJudge)
    assert judge_timeout(enabled) == 30
    assert enabled == PersonalJudge(name, executable, "/usr/bin")
    assert enabled.profile.harness == f"personal_{name}_v1"


@pytest.mark.parametrize(
    "settings",
    [{"KORA_PERSONAL_JUDGE": "true"}, CONFIG | {"KORA_PERSONAL_JUDGE": "1"}],
)
def test_personal_judge_refuses_ambiguous_settings(
    settings: dict[str, str], tmp_path: Path
) -> None:
    executable = tmp_path / "pi"

    with pytest.raises(ValueError, match="invalid personal judge") as error:
        personal_judge(settings, "pi", executable, "/usr/bin")

    assert "private-canary" not in str(error.value)
