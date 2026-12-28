import asyncio
import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest

from kora.api.judge_worker import (
    JudgeInstallation,
    TeamJudgePeer,
    configured_installation,
)
from kora.engine.agent_node_config import JudgePolicy
from kora.engine.judge import Live
from kora.protocols.agent_node import AgentNodeSpec
from tests.api.test_judge_actions import Peer
from tests.engine.test_agent_node_config import POLICY, REVIEWER, SPEC, review_spec
from tests.engine.test_judge import CONSEQUENCE, RUBRIC, request

PEER_VALUE = "peer-test-credential"


@dataclass
class TeamTransport(httpx.AsyncBaseTransport):
    peer: Peer
    requests: list[httpx.Request] = field(default_factory=list[httpx.Request])

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.url.host == "8.8.8.8"
        assert request.headers["host"] == "judge.example"
        assert request.extensions["sni_hostname"] == "judge.example"
        assert request.headers["authorization"] == "Bearer " + PEER_VALUE
        data = await self.peer.post(json.loads(request.content))
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=httpx.ByteStream(data),
        )


async def resolve(host: str, port: int) -> tuple[str, ...]:
    assert host == "judge.example"
    assert port == 443
    return ("8.8.8.8",)


def environment(spec: AgentNodeSpec, socket: str | None = None) -> dict[str, str]:
    policy = POLICY.model_copy(update={"targets": (spec.target,)})
    config = {
        "policies": {"ns": policy.model_dump(mode="json")},
        **({"socket": socket} if socket else {"url": "https://judge.example/v1"}),
    }
    return {"KORA_JUDGE_CONFIG": json.dumps(config)} | (
        {} if socket else {"KORA_JUDGE_TOKEN": PEER_VALUE}
    )


async def execute(installation: JudgeInstallation, spec: AgentNodeSpec) -> Live:
    job = await installation.preflight("ns", spec, RUBRIC)
    reply = await installation.submit("ns", job, request(answer=CONSEQUENCE), "a" * 64)
    assert isinstance(reply.execution, Live)
    return reply.execution


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
async def test_team_selects_exact_registered_harness(harness: str) -> None:
    spec = review_spec(harness=harness, model=harness + "-judge")
    peer = Peer(REVIEWER.model_copy(update={"target": spec.target}))
    configured = configured_installation(environment(spec))
    assert configured
    assert isinstance(configured.peer, TeamJudgePeer)
    target = replace(configured.peer, resolve=resolve, transport=TeamTransport(peer))

    usage = await execute(replace(configured, peer=target), spec)

    assert usage.cost_microusd == 7
    assert usage.input_tokens == 20
    assert usage.output_tokens == 12
    assert peer.calls[0].spec == spec
    assert configured.policy("foreign") == JudgePolicy()
    assert PEER_VALUE not in repr(configured)


@pytest.mark.asyncio
@pytest.mark.parametrize(("seconds", "expected"), [(60, 10), (6, 6)])
async def test_judge_transport_timeouts(seconds: int, expected: int) -> None:
    limits = SPEC.limits.model_copy(update={"seconds": seconds})
    spec = SPEC.model_copy(update={"limits": limits})
    transport = TeamTransport(Peer())
    peer = TeamJudgePeer("https://judge.example/v1", PEER_VALUE, resolve, transport)
    installation = JudgeInstallation({"ns": POLICY}, peer)

    await execute(installation, spec)

    inventory, submission = transport.requests
    assert inventory.extensions["timeout"] == httpx.Timeout(2).as_dict()
    assert submission.extensions["timeout"] == httpx.Timeout(expected).as_dict()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
async def test_personal_judge_uses_only_its_private_socket(harness: str) -> None:
    spec = review_spec(harness=harness, model=harness + "-judge")
    peer = Peer(REVIEWER.model_copy(update={"target": spec.target}))
    requests: list[bytes] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            requests.append(headers)
            length = int(headers.lower().split(b"content-length: ")[1].split(b"\r")[0])
            data = await peer.post(json.loads(await reader.readexactly(length)))
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                + str(len(data)).encode()
                + b"\r\nConnection: close\r\n\r\n"
                + data
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    with TemporaryDirectory(dir=".") as directory:
        path = str(Path(directory).absolute() / "judge")
        configured = configured_installation(environment(spec, path), personal=True)
        assert configured
        async with await asyncio.start_unix_server(serve, path):
            usage = await execute(configured, spec)

    assert len(requests) == 2
    assert all(data.startswith(b"POST /judge ") for data in requests)
    assert not any(b"authorization" in data.lower() for data in requests)
    assert usage.cost_microusd == 7
    assert peer.calls[0].spec == spec


@pytest.mark.parametrize("personal", [True, False])
def test_installations_refuse_mixed_or_missing_credentials(personal: bool) -> None:
    spec = review_spec()
    mixed = environment(spec, None if personal else "/private/judge")
    missing = environment(spec, "relative" if personal else None)
    missing.pop("KORA_JUDGE_TOKEN", None)

    with pytest.raises(ValueError, match="invalid judge installation"):
        configured_installation(mixed, personal=personal)
    with pytest.raises(ValueError, match="invalid judge installation"):
        configured_installation(missing, personal=personal)

    assert configured_installation({}, personal=personal) is None
