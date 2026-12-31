import asyncio
import json
import math
import os
import re
import ssl
from collections.abc import Mapping
from pathlib import Path
from types import TracebackType
from typing import Final, Self
from urllib.parse import quote

import httpx
from pydantic import ValidationError
from pydantic_core import PydanticCustomError

from kora.client.errors import (
    ApiError,
    ApiErrorFields,
    ClientError,
    Correlation,
    Failure,
    Outcome,
)
from kora.client.transport import (
    API_STATUSES,
    JSON_DEPTH,
    REQUEST_ID,
    TOKEN,
    direct_origin,
    reject_constant,
    unique_object,
    verified_context,
)
from kora.ir.json import JsonObject, JsonShapeError, parse_json_object
from kora.models.errors import ApiErrorCode, require_api_error_fields
from kora.models.team_http_worker import (
    MAX_SEAL_REQUEST_BYTES,
    MAX_WORKER_AGENT_RESPONSE_BYTES,
    MAX_WORKER_INPUTS_BYTES,
    PATCH_HEADER,
    WORKER_AGENT_COMPLETE_PATH,
    WORKER_AGENT_SEAL_PATH,
    WORKER_INPUTS_PATH,
    WorkerAgentCompleteRequest,
    WorkerAgentCompleteResponse,
    WorkerAgentSealRequest,
    WorkerAgentSealResponse,
    WorkerGrant,
    WorkerInputs,
    WorkerInputsRequest,
)
from kora.observability.errors import raise_safe

WORKER_AUTH_VARIABLE: Final[str] = "KORA_WORKER_TOKEN"
IDENTIFIER_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._-]{1,255}$")


def _safe_request_id(value: str, token: str) -> str | None:
    if REQUEST_ID.fullmatch(value) and token not in value:
        return value
    return None


def _encode_request(
    model: WorkerGrant,
    max_bytes: int,
) -> bytes:
    if isinstance(model, WorkerAgentCompleteRequest):
        exclude = {"error_class"} if model.error_class is None else {"result"}
        encoded = model.model_dump_json(exclude=exclude).encode("utf-8")
    else:
        encoded = model.model_dump_json().encode("utf-8")
    if len(encoded) > max_bytes:
        raise_safe(ClientError(Failure.SCHEMA, Outcome.NOT_SENT))
    return encoded


def _decode_json_object(content: bytes, limit: int, *, success: bool) -> JsonObject:
    try:
        raw: object = json.loads(
            content.decode("utf-8"),
            object_pairs_hook=unique_object,
            parse_constant=reject_constant,
        )
        return parse_json_object(raw, max_depth=JSON_DEPTH, max_bytes=limit)
    except (UnicodeDecodeError, ValueError, RecursionError, JsonShapeError):
        reason = Failure.JSON if success else Failure.STATUS_ENVELOPE
        raise_safe(ClientError(reason, Outcome.UNKNOWN))


def _check_attempt_id(attempt_id: str) -> str:
    if (
        type(attempt_id) is not str
        or attempt_id in (".", "..")
        or IDENTIFIER_PATTERN.fullmatch(attempt_id) is None
    ):
        raise_safe(ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT))
    return quote(attempt_id, safe="").replace(".", "%2E")


class TeamHttpWorkerClient:
    """Thin async HTTP client for stateless team worker seal and complete calls."""

    def __init__(
        self,
        origin: str,
        token: str,
        *,
        request_timeout: float = 15.0,
        ca_bundle: Path | None = None,
        proxy: str | None = None,
        response_limit: int = MAX_WORKER_AGENT_RESPONSE_BYTES,
    ) -> None:
        if proxy is not None:
            raise_safe(ClientError(Failure.PROXY_POLICY, Outcome.NOT_SENT))
        if type(token) is not str or TOKEN.fullmatch(token) is None:
            raise_safe(ValueError("A valid worker bearer token is required."))
        if not math.isfinite(request_timeout) or request_timeout <= 0:
            raise_safe(ValueError("The request timeout must be positive and finite."))
        if (
            type(response_limit) is not int
            or not 0 < response_limit <= MAX_WORKER_AGENT_RESPONSE_BYTES
        ):
            raise_safe(
                ValueError(
                    "The response limit must be between 1 and "
                    f"{MAX_WORKER_AGENT_RESPONSE_BYTES}."
                )
            )
        try:
            origin_url = direct_origin(origin)
        except ClientError as error:
            raise_safe(error)
        self._origin = origin_url
        self._token = token
        self._token_bytes = token.encode("utf-8")
        self._timeout = request_timeout
        self._response_limit = response_limit
        if self._origin.scheme != "https" and ca_bundle is not None:
            raise_safe(ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT))
        verify: ssl.SSLContext | bool
        if self._origin.scheme == "https":
            try:
                verify = verified_context(ca_bundle)
            except ClientError as error:
                raise_safe(error)
        else:
            verify = True
        self._client = httpx.AsyncClient(
            verify=verify,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(request_timeout),
        )

    @classmethod
    def from_environment(
        cls,
        origin: str,
        env: Mapping[str, str] | None = None,
        *,
        request_timeout: float = 15.0,
        ca_bundle: Path | None = None,
        proxy: str | None = None,
        response_limit: int = MAX_WORKER_AGENT_RESPONSE_BYTES,
    ) -> Self:
        """Create a worker HTTP client authenticated with KORA_WORKER_TOKEN."""
        source = os.environ if env is None else env
        token = source.get(WORKER_AUTH_VARIABLE)
        if token is None:
            raise_safe(ValueError("KORA_WORKER_TOKEN is required."))
        return cls(
            origin,
            token,
            request_timeout=request_timeout,
            ca_bundle=ca_bundle,
            proxy=proxy,
            response_limit=response_limit,
        )

    def __repr__(self) -> str:
        return f"{type(self).__name__}(origin={str(self._origin)!r})"

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying HTTP connection pool."""
        await self._client.aclose()

    async def inputs(
        self, attempt_id: str, request: WorkerInputsRequest
    ) -> WorkerInputs:
        path = WORKER_INPUTS_PATH.format(attempt_id=_check_attempt_id(attempt_id))
        payload = _encode_request(request, MAX_SEAL_REQUEST_BYTES)
        value, correlation = await self._post(path, payload, inputs=True)
        try:
            response = WorkerInputs.model_validate(value)
        except ValidationError:
            raise_safe(ClientError(Failure.SCHEMA, Outcome.UNKNOWN, correlation))
        if response.attempt_id != attempt_id:
            raise_safe(ClientError(Failure.SCHEMA, Outcome.UNKNOWN, correlation))
        return response

    async def seal(
        self, attempt_id: str, request: WorkerAgentSealRequest
    ) -> WorkerAgentSealResponse:
        """Seal an attempt's canonical request digest over HTTP."""
        segment = _check_attempt_id(attempt_id)
        payload = _encode_request(request, MAX_SEAL_REQUEST_BYTES)
        path = WORKER_AGENT_SEAL_PATH.format(attempt_id=segment)
        value, correlation = await self._post(path, payload, seal=True)
        try:
            response = WorkerAgentSealResponse.model_validate(value)
        except ValidationError:
            raise_safe(ClientError(Failure.SCHEMA, Outcome.UNKNOWN, correlation))
        if (
            response.attempt_id != attempt_id
            or response.request_digest != request.request_digest
        ):
            raise_safe(ClientError(Failure.SCHEMA, Outcome.UNKNOWN, correlation))
        return response

    async def complete(
        self, attempt_id: str, request: WorkerAgentCompleteRequest
    ) -> WorkerAgentCompleteResponse:
        """Complete a sealed attempt with a bounded JSON result or error class."""
        segment = _check_attempt_id(attempt_id)
        payload = _encode_request(request, request.byte_limit)
        path = WORKER_AGENT_COMPLETE_PATH.format(attempt_id=segment)
        value, correlation = await self._post(path, payload)
        try:
            response = WorkerAgentCompleteResponse.model_validate(value)
        except ValidationError:
            raise_safe(ClientError(Failure.SCHEMA, Outcome.UNKNOWN, correlation))
        if (
            response.attempt_id != attempt_id
            or response.request_digest != request.request_digest
        ):
            raise_safe(ClientError(Failure.SCHEMA, Outcome.UNKNOWN, correlation))
        return response

    async def _post(
        self, path: str, payload: bytes, *, inputs: bool = False, seal: bool = False
    ) -> tuple[JsonObject, Correlation]:
        limit = MAX_WORKER_INPUTS_BYTES if inputs else self._response_limit
        if (
            not path.startswith("/")
            or path.startswith("//")
            or any(char in path for char in "\\?#")
        ):
            raise_safe(ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT))
        url = self._origin.copy_with(path=path)
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        }
        if seal:
            headers[PATCH_HEADER] = "1"
        correlation = Correlation()
        deadline = asyncio.get_running_loop().time() + self._timeout
        try:
            async with (
                asyncio.timeout_at(deadline),
                self._client.stream(
                    "POST", url, content=payload, headers=headers
                ) as response,
            ):
                status = response.status_code
                ids = response.headers.get_list("X-Request-ID")
                request_id = (
                    _safe_request_id(ids[0], self._token) if len(ids) == 1 else None
                )
                correlation = Correlation(request_id)
                if status != 200 and not 400 <= status < 600:
                    raise_safe(
                        ClientError(
                            Failure.STATUS_ENVELOPE, Outcome.UNKNOWN, correlation
                        )
                    )
                if (
                    response.headers.get("content-encoding", "identity").lower()
                    != "identity"
                ):
                    raise_safe(
                        ClientError(
                            Failure.STATUS_ENVELOPE, Outcome.UNKNOWN, correlation
                        )
                    )
                content = bytearray()
                async for chunk in response.aiter_raw():
                    if len(chunk) > limit - len(content):
                        raise_safe(
                            ClientError(
                                Failure.RESPONSE_LIMIT, Outcome.UNKNOWN, correlation
                            )
                        )
                    content.extend(chunk)
        except TimeoutError:
            raise_safe(ClientError(Failure.DEADLINE, Outcome.UNKNOWN, correlation))
        except httpx.PoolTimeout:
            raise_safe(ClientError(Failure.POOL, Outcome.NOT_SENT, correlation))
        except httpx.TimeoutException:
            raise_safe(ClientError(Failure.DEADLINE, Outcome.UNKNOWN, correlation))
        except httpx.ConnectError:
            raise_safe(ClientError(Failure.CONNECTION, Outcome.NOT_SENT, correlation))
        except httpx.HTTPError:
            raise_safe(ClientError(Failure.STREAM, Outcome.UNKNOWN, correlation))
        raw_bytes = bytes(content)
        if self._token_bytes in raw_bytes:
            raise_safe(
                ClientError(Failure.STATUS_ENVELOPE, Outcome.UNKNOWN, correlation)
            )
        value = _decode_json_object(raw_bytes, limit, success=status == 200)
        if status >= 400:
            raise_safe(self._api_error(value, raw_bytes, status, correlation))
        return value, correlation

    def _api_error(
        self,
        value: JsonObject,
        content: bytes,
        status: int,
        correlation: Correlation,
    ) -> ApiError:
        try:
            error = ApiErrorFields.model_validate(value.get("error"))
            expected_status = API_STATUSES.get(error.code)
            if expected_status is not None:
                if expected_status != status:
                    raise_safe(
                        ClientError(
                            Failure.STATUS_ENVELOPE, Outcome.UNKNOWN, correlation
                        )
                    )
                require_api_error_fields(
                    ApiErrorCode(error.code), error.message, error.retryable
                )
        except (ValidationError, PydanticCustomError):
            raise_safe(
                ClientError(Failure.STATUS_ENVELOPE, Outcome.UNKNOWN, correlation)
            )
        original = _safe_request_id(error.request_id, self._token)
        merged = Correlation(
            correlation.request_id,
            original
            if correlation.request_id is not None and original != correlation.request_id
            else None,
        )
        return ApiError(status, error.code, value, content, merged)
