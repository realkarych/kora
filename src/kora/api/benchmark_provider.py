import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from secrets import token_hex
from typing import Annotated, Protocol

import httpx
from pydantic import Field, TypeAdapter

from kora.api.review_judge import judge_endpoint, post_https, resolve_judge
from kora.ir.cost import Money, Token
from kora.ir.vcs_ref_json import canonical_bytes, decode_strict_json
from kora.models.errors import WireRecord
from kora.models.graphs import OpaqueObject
from kora.models.live_benchmark import MatrixProfile
from kora.models.runs import GraphVersionReference
from kora.observability.settings import MIN_SECRET_LENGTH
from kora.protocols.eval_cases import Reference
from kora.protocols.identity import Sha256


class Inference(WireRecord):
    profile: MatrixProfile
    version_id: GraphVersionReference
    deployment_digest: Sha256
    prompt: str
    data: OpaqueObject
    output_schema: OpaqueObject
    nonce: Sha256 = Field(default_factory=lambda: token_hex(32))

    @property
    def digest(self) -> str:
        return sha256(canonical_bytes(self.model_dump(mode="json"))).hexdigest()


class InferenceReply(WireRecord):
    request_digest: Sha256
    harness: Reference
    model: Reference
    output: OpaqueObject
    input_tokens: Token
    output_tokens: Token
    usd_estimate: Money | None


class BenchmarkProvider(Protocol):
    @property
    def profiles(self) -> tuple[MatrixProfile, ...]: ...
    @property
    def identity(self) -> str: ...
    async def infer(self, request: Inference) -> InferenceReply: ...


@dataclass(frozen=True)
class RemoteBenchmark:
    url: str
    profiles: tuple[MatrixProfile, ...]
    token: str = field(repr=False)
    resolve: Callable[[str, int], Awaitable[tuple[str, ...]]] = resolve_judge
    transport: httpx.AsyncBaseTransport | None = field(default=None, repr=False)

    @property
    def identity(self) -> str:
        return sha256(self.url.encode()).hexdigest()

    async def infer(self, request: Inference) -> InferenceReply:
        data = await post_https(
            self.url,
            self.token,
            {
                "request_digest": request.digest,
                "request": request.model_dump(mode="json"),
                "tools": [],
                "max_output_tokens": 512,
            },
            self.resolve,
            self.transport,
            timeout=10,
        )
        return InferenceReply.model_validate_json(data)


Profiles = TypeAdapter(
    Annotated[tuple[MatrixProfile, ...], Field(min_length=1, max_length=32)]
)


def configured_benchmark(environment: Mapping[str, str]) -> RemoteBenchmark | None:
    url = environment.get("KORA_BENCHMARK_URL", "")
    token = environment.get("KORA_BENCHMARK_TOKEN", "")
    raw = environment.get("KORA_BENCHMARK_PROFILES", "")
    if not (url or token or raw):
        return None
    try:
        judge_endpoint(url)
        profiles = Profiles.validate_python(decode_strict_json(raw.encode(), 16384, 5))
        if (
            len(token) < MIN_SECRET_LENGTH
            or not re.fullmatch("[!-~]{1,4096}", token)
            or len({row.name for row in profiles}) != len(profiles)
        ):
            raise ValueError()
    except (ValueError, httpx.InvalidURL):
        raise ValueError("invalid benchmark configuration") from None
    return RemoteBenchmark(url, profiles, token)
