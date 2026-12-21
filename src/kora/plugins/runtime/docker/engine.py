import json
import math
import re
import socket
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import Protocol, cast
from urllib.parse import quote, urlencode

from kora.plugins.runtime.docker.spec import JsonObject

ENGINE_API_VERSION = "v1.45"
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_RESPONSE_BYTES = 262_144

_CONTAINER_ID_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_SAFE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


class EngineError(RuntimeError):
    """Structured non-sensitive error returned by the Docker Engine 1.45 client."""

    def __init__(
        self,
        code: str,
        *,
        method: str = "",
        endpoint: str = "",
        status: int | None = None,
    ) -> None:
        self.code = code
        self.method = method
        self.endpoint = endpoint
        self.status = status
        parts = [f"engine_error={code}"]
        if status is not None:
            parts.append(f"status={status}")
        if method:
            parts.append(f"method={method}")
        if endpoint:
            parts.append(f"endpoint={endpoint}")
        super().__init__(" ".join(parts))


def validate_container_id(value: object) -> str:
    if not isinstance(value, str) or not _CONTAINER_ID_PATTERN.fullmatch(value):
        raise EngineError("invalid_container_id")
    return value


def _validate_resource_name(value: str, code: str) -> str:
    if not _SAFE_NAME_PATTERN.fullmatch(value):
        raise EngineError(code)
    return value


def _decode_json_object(
    payload: bytes, *, method: str, endpoint: str, status: int
) -> JsonObject:
    try:
        decoded: object = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise EngineError(
            "invalid_response", method=method, endpoint=endpoint, status=status
        ) from None
    if not isinstance(decoded, dict):
        raise EngineError(
            "invalid_response", method=method, endpoint=endpoint, status=status
        )
    return cast(JsonObject, decoded)


def _decode_json_array(
    payload: bytes, *, method: str, endpoint: str, status: int
) -> list[JsonObject]:
    try:
        decoded: object = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise EngineError(
            "invalid_response", method=method, endpoint=endpoint, status=status
        ) from None
    if not isinstance(decoded, list):
        raise EngineError(
            "invalid_response", method=method, endpoint=endpoint, status=status
        )
    items: list[JsonObject] = []
    for entry in cast(list[object], decoded):
        if not isinstance(entry, dict):
            raise EngineError(
                "invalid_response", method=method, endpoint=endpoint, status=status
            )
        items.append(cast(JsonObject, entry))
    return items


class DockerEngine(Protocol):
    """Minimal Docker Engine 1.45 operations used by the runtime adapter."""

    def info(self) -> JsonObject: ...

    def inspect_image(self, image_ref: str) -> JsonObject | None: ...

    def create_volume(self, name: str, labels: Mapping[str, str]) -> JsonObject: ...

    def inspect_volume(self, name: str) -> JsonObject | None: ...

    def remove_volume(self, name: str, *, force: bool = True) -> None: ...

    def create_container(self, name: str, spec: Mapping[str, object]) -> JsonObject: ...

    def inspect_container(self, container_id_or_name: str) -> JsonObject | None: ...

    def list_containers_by_labels(
        self, labels: Mapping[str, str], *, include_stopped: bool = True
    ) -> list[JsonObject]: ...

    def start_container(self, container_id: str) -> None: ...

    def stop_container(
        self, container_id: str, *, timeout_seconds: int = 10
    ) -> None: ...

    def remove_container_and_volume(
        self, container_id: str, volume_name: str
    ) -> None: ...

    def remove_unstarted_container(self, container_id: str) -> None: ...


@dataclass(frozen=True)
class EngineClient:
    """Bounded Unix-socket HTTP client for Docker Engine API 1.45."""

    socket_path: str
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES

    def __post_init__(self) -> None:
        if not self.socket_path or "\x00" in self.socket_path:
            raise EngineError("invalid_socket_path")
        if (
            isinstance(self.timeout_seconds, bool)
            or not math.isfinite(self.timeout_seconds)
            or self.timeout_seconds <= 0
        ):
            raise EngineError("invalid_timeout")
        if isinstance(self.max_response_bytes, bool) or self.max_response_bytes <= 0:
            raise EngineError("invalid_response_limit")

    @classmethod
    def from_path(
        cls,
        path: Path,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    ) -> "EngineClient":
        return cls(
            socket_path=str(path),
            timeout_seconds=timeout_seconds,
            max_response_bytes=max_response_bytes,
        )

    def _raw_request(
        self,
        method: str,
        endpoint: str,
        *,
        query: str = "",
        body: Mapping[str, object] | None = None,
        allowed_statuses: frozenset[int],
        stop_grace: int = 0,
    ) -> tuple[int, bytes]:
        request_path = f"/{ENGINE_API_VERSION}/{endpoint}"
        if query:
            request_path = f"{request_path}?{query}"
        encoded_body = None if body is None else json.dumps(dict(body)).encode("utf-8")
        headers = {"Accept": "application/json"}
        if encoded_body is not None:
            headers["Content-Type"] = "application/json"
        try:
            with (
                closing(
                    HTTPConnection("localhost", timeout=self.timeout_seconds)
                ) as connection,
                socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as local,
            ):
                local.settimeout(self.timeout_seconds)
                local.connect(self.socket_path)
                connection.sock = local
                connection.request(method, request_path, encoded_body, headers)
                if stop_grace:
                    local.settimeout(self.timeout_seconds + stop_grace)
                with connection.getresponse() as response:
                    status = response.status
                    if status not in allowed_statuses:
                        raise EngineError(
                            "unexpected_status",
                            method=method,
                            endpoint=endpoint,
                            status=status,
                        )
                    if status in (204, 304, 404):
                        return status, b""
                    payload = response.read(self.max_response_bytes + 1)
                    if len(payload) > self.max_response_bytes:
                        raise EngineError(
                            "response_too_large",
                            method=method,
                            endpoint=endpoint,
                            status=status,
                        )
                    return status, payload
        except TimeoutError:
            raise EngineError("timeout", method=method, endpoint=endpoint) from None
        except (OSError, HTTPException):
            raise EngineError(
                "transport_error", method=method, endpoint=endpoint
            ) from None

    def info(self) -> JsonObject:
        status, payload = self._raw_request(
            "GET", "info", allowed_statuses=frozenset({200})
        )
        return _decode_json_object(
            payload, method="GET", endpoint="info", status=status
        )

    def inspect_image(self, image_ref: str) -> JsonObject | None:
        if (
            not image_ref
            or len(image_ref) > 512
            or "\x00" in image_ref
            or ".." in image_ref
        ):
            raise EngineError("invalid_image_ref")
        endpoint = f"images/{quote(image_ref, safe='')}/json"
        status, payload = self._raw_request(
            "GET", endpoint, allowed_statuses=frozenset({200, 404})
        )
        if status == 404:
            return None
        return _decode_json_object(
            payload, method="GET", endpoint=endpoint, status=status
        )

    def create_volume(self, name: str, labels: Mapping[str, str]) -> JsonObject:
        validated = _validate_resource_name(name, "invalid_volume_name")
        status, payload = self._raw_request(
            "POST",
            "volumes/create",
            body={"Name": validated, "Driver": "local", "Labels": dict(labels)},
            allowed_statuses=frozenset({201}),
        )
        return _decode_json_object(
            payload, method="POST", endpoint="volumes/create", status=status
        )

    def inspect_volume(self, name: str) -> JsonObject | None:
        validated = _validate_resource_name(name, "invalid_volume_name")
        endpoint = f"volumes/{quote(validated, safe='')}"
        status, payload = self._raw_request(
            "GET", endpoint, allowed_statuses=frozenset({200, 404})
        )
        if status == 404:
            return None
        return _decode_json_object(
            payload, method="GET", endpoint=endpoint, status=status
        )

    def remove_volume(self, name: str, *, force: bool = True) -> None:
        validated = _validate_resource_name(name, "invalid_volume_name")
        endpoint = f"volumes/{quote(validated, safe='')}"
        query = urlencode({"force": "1" if force else "0"})
        self._raw_request(
            "DELETE",
            endpoint,
            query=query,
            allowed_statuses=frozenset({204, 404}),
        )

    def create_container(self, name: str, spec: Mapping[str, object]) -> JsonObject:
        validated = _validate_resource_name(name, "invalid_container_name")
        query = urlencode({"name": validated})
        status, payload = self._raw_request(
            "POST",
            "containers/create",
            query=query,
            body=spec,
            allowed_statuses=frozenset({201}),
        )
        return _decode_json_object(
            payload, method="POST", endpoint="containers/create", status=status
        )

    def inspect_container(self, container_id_or_name: str) -> JsonObject | None:
        validated = _validate_resource_name(
            container_id_or_name, "invalid_container_id"
        )
        endpoint = f"containers/{quote(validated, safe='')}/json"
        status, payload = self._raw_request(
            "GET", endpoint, allowed_statuses=frozenset({200, 404})
        )
        if status == 404:
            return None
        return _decode_json_object(
            payload, method="GET", endpoint=endpoint, status=status
        )

    def list_containers_by_labels(
        self, labels: Mapping[str, str], *, include_stopped: bool = True
    ) -> list[JsonObject]:
        label_filters = [f"{key}={value}" for key, value in sorted(labels.items())]
        encoded_filters = json.dumps({"label": label_filters}, separators=(",", ":"))
        query = urlencode(
            {"all": "1" if include_stopped else "0", "filters": encoded_filters}
        )
        status, payload = self._raw_request(
            "GET",
            "containers/json",
            query=query,
            allowed_statuses=frozenset({200}),
        )
        return _decode_json_array(
            payload, method="GET", endpoint="containers/json", status=status
        )

    def start_container(self, container_id: str) -> None:
        validated = validate_container_id(container_id)
        endpoint = f"containers/{quote(validated, safe='')}/start"
        self._raw_request("POST", endpoint, allowed_statuses=frozenset({204}))

    def stop_container(self, container_id: str, *, timeout_seconds: int = 10) -> None:
        validated = validate_container_id(container_id)
        if isinstance(timeout_seconds, bool) or timeout_seconds < 0:
            raise EngineError("invalid_timeout")
        endpoint = f"containers/{quote(validated, safe='')}/stop"
        query = urlencode({"t": str(timeout_seconds)})
        self._raw_request(
            "POST",
            endpoint,
            query=query,
            allowed_statuses=frozenset({204, 304}),
            stop_grace=timeout_seconds,
        )

    def remove_unstarted_container(self, container_id: str) -> None:
        validated = validate_container_id(container_id)
        self._raw_request(
            "DELETE",
            f"containers/{validated}",
            query="force=0&v=0",
            allowed_statuses=frozenset({204}),
        )

    def remove_container_and_volume(self, container_id: str, volume_name: str) -> None:
        validated_id = validate_container_id(container_id)
        validated_volume = _validate_resource_name(volume_name, "invalid_volume_name")
        container_endpoint = f"containers/{quote(validated_id, safe='')}"
        self._raw_request(
            "DELETE",
            container_endpoint,
            query="force=1&v=1",
            allowed_statuses=frozenset({204, 404}),
        )
        if self.inspect_container(validated_id) is not None:
            raise EngineError(
                "resource_still_present",
                method="GET",
                endpoint=f"{container_endpoint}/json",
            )
        if self.inspect_volume(validated_volume) is not None:
            self.remove_volume(validated_volume, force=True)
        if self.inspect_volume(validated_volume) is not None:
            raise EngineError(
                "resource_still_present",
                method="GET",
                endpoint=f"volumes/{quote(validated_volume, safe='')}",
            )
