import json
import secrets
import socket
import socketserver
import tempfile
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs, unquote, urlsplit

from kora.plugins.runtime.docker.spec import JsonObject


@dataclass
class RecordedRequest:
    method: str
    path: str
    query: str
    body: JsonObject | None


def _empty_objects() -> dict[str, JsonObject]:
    return {}


def _empty_names() -> dict[str, str]:
    return {}


def _empty_requests() -> list[RecordedRequest]:
    return []


@dataclass
class FakeEngineState:
    cgroup_version: str = "2"
    on_attach: Callable[[str, socket.socket], None] | None = None
    on_inspect: Callable[[str, JsonObject], None] | None = None
    images: dict[str, JsonObject] = field(default_factory=_empty_objects)
    volumes: dict[str, JsonObject] = field(default_factory=_empty_objects)
    containers: dict[str, JsonObject] = field(default_factory=_empty_objects)
    container_names: dict[str, str] = field(default_factory=_empty_names)
    requests: list[RecordedRequest] = field(default_factory=_empty_requests)
    override_raw_body: bytes | None = None
    override_status: int | None = None
    delay_seconds: float = 0.0
    keep_container_on_delete: bool = False
    keep_volume_on_delete: bool = False
    stop_status: int = 204
    response_marker: str = ""
    lock: threading.Lock = field(default_factory=threading.Lock)

    def add_container_record(
        self,
        container_id: str,
        name: str,
        spec: JsonObject,
        *,
        image_id: str | None = None,
        status: str = "created",
        pid: int = 0,
        started_at: str = "0001-01-01T00:00:00Z",
        finished_at: str = "0001-01-01T00:00:00Z",
        exit_code: int = 0,
        oom_killed: bool = False,
        restart_count: int = 0,
    ) -> JsonObject:
        host = cast(JsonObject, spec.get("HostConfig", {}))
        raw_mounts = host.get("Mounts", [])
        mounts: list[JsonObject] = []
        if isinstance(raw_mounts, list):
            for entry in cast(list[object], raw_mounts):
                if isinstance(entry, dict):
                    item = cast(JsonObject, entry)
                    source = item.get("Source", "")
                    mounts.append(
                        {
                            "Type": item.get("Type", "volume"),
                            "Name": source,
                            "Source": f"/var/lib/docker/volumes/{source}/_data",
                            "Destination": item.get("Target", "/work"),
                            "Driver": "local",
                            "RW": not bool(item.get("ReadOnly", False)),
                        }
                    )
        config: JsonObject = {
            "Image": spec.get("Image", ""),
            "User": spec.get("User", ""),
            "Entrypoint": spec.get("Entrypoint", []),
            "Labels": dict(cast(dict[str, str], spec.get("Labels", {}))),
        }
        for field_name in (
            "Cmd",
            "Env",
            "WorkingDir",
            "Tty",
            "OpenStdin",
            "StdinOnce",
            "AttachStdin",
            "AttachStdout",
            "AttachStderr",
        ):
            if field_name in spec:
                config[field_name] = spec[field_name]
        record: JsonObject = {
            "Id": container_id,
            "Name": f"/{name}",
            "Image": image_id if image_id is not None else spec.get("Image", ""),
            "Config": config,
            "HostConfig": dict(host),
            "Mounts": mounts,
            "RestartCount": restart_count,
            "State": {
                "Status": status,
                "Pid": pid,
                "StartedAt": started_at,
                "FinishedAt": finished_at,
                "ExitCode": exit_code,
                "OOMKilled": oom_killed,
            },
        }
        with self.lock:
            self.containers[container_id] = record
            self.container_names[name] = container_id
        return record


def _labels_match(labels: dict[str, str], filters: list[str]) -> bool:
    for expression in filters:
        name, value = expression.split("=", 1)
        if labels.get(name) != value:
            return False
    return True


def _build_handler(
    state: FakeEngineState,
    closing: threading.Event,
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def address_string(self) -> str:
            return "unix-local"

        def _send_json(self, status: int, payload: object) -> None:
            encoded = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def _send_empty(self, status: int) -> None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _read_body(self) -> JsonObject | None:
            raw_length = self.headers.get("Content-Length")
            if raw_length is None:
                return None
            length = int(raw_length)
            if length <= 0:
                return None
            decoded: object = json.loads(self.rfile.read(length))
            if isinstance(decoded, dict):
                return cast(JsonObject, decoded)
            return None

        def _handle(self, method: str) -> None:
            parsed = urlsplit(self.path)
            body = self._read_body()
            with state.lock:
                state.requests.append(
                    RecordedRequest(
                        method=method,
                        path=parsed.path,
                        query=parsed.query,
                        body=body,
                    )
                )
                delay = state.delay_seconds
                override_raw = state.override_raw_body
                override_status = state.override_status
                response_marker = state.response_marker
            if delay > 0 and closing.wait(delay):
                return
            if override_status is not None and override_raw is None:
                encoded = json.dumps({"message": response_marker}).encode("utf-8")
                self.send_response(override_status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)
                return
            if override_raw is not None:
                status = override_status if override_status is not None else 200
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(override_raw)))
                self.end_headers()
                self.wfile.write(override_raw)
                return
            self._dispatch(method, parsed.path, parse_qs(parsed.query), body)

        def _mount_volumes(self, body: JsonObject) -> None:
            host = cast(JsonObject, body.get("HostConfig", {}))
            mounts = host.get("Mounts", [])
            if not isinstance(mounts, list):
                return
            for item in cast(list[object], mounts):
                if not isinstance(item, dict):
                    continue
                name = str(cast(JsonObject, item).get("Source", ""))
                if name:
                    with state.lock:
                        state.volumes.setdefault(
                            name, {"Name": name, "Driver": "local"}
                        )

        def _create_container(
            self, query: dict[str, list[str]], body: JsonObject | None
        ) -> None:
            if body is None:
                self._send_json(400, {"message": "missing body"})
                return
            name_values = query.get("name", [])
            name = name_values[0] if name_values else secrets.token_hex(8)
            image = str(body.get("Image", ""))
            with state.lock:
                image_record = state.images.get(image)
            if image_record is None:
                self._send_json(404, {"message": "image not found"})
                return
            container_id = secrets.token_hex(32)
            self._mount_volumes(body)
            state.add_container_record(
                container_id,
                name,
                body,
                image_id=str(image_record.get("Id", image)),
            )
            self._send_json(201, {"Id": container_id, "Warnings": []})

        def _list_containers(self, query: dict[str, list[str]]) -> None:
            include_all = query.get("all", ["0"])[0] == "1"
            raw_filters = query.get("filters", ["{}"])[0]
            filters = cast(JsonObject, json.loads(raw_filters))
            label_filters = cast(list[str], filters.get("label", []))
            matches: list[JsonObject] = []
            with state.lock:
                for item in state.containers.values():
                    container_state = cast(JsonObject, item["State"])
                    if not include_all and container_state.get("Status") != "running":
                        continue
                    config = cast(JsonObject, item["Config"])
                    labels = cast(dict[str, str], config.get("Labels", {}))
                    if _labels_match(labels, label_filters):
                        matches.append(
                            {
                                "Id": item["Id"],
                                "Names": [item["Name"]],
                                "Labels": labels,
                                "State": container_state.get("Status"),
                            }
                        )
            self._send_json(200, matches)

        def _delete_container(
            self, remainder: str, query: dict[str, list[str]]
        ) -> None:
            target = unquote(remainder)
            with state.lock:
                record = state.containers.get(target)
                if record is None:
                    self._send_json(404, {"message": "container not found"})
                    return
                remove_volumes = query.get("v", ["0"])[0] == "1"
                if (
                    query.get("force", ["0"])[0] != "1"
                    and cast(JsonObject, record["State"])["Status"] == "running"
                ):
                    self._send_json(409, {"message": "running"})
                    return
                if not state.keep_container_on_delete:
                    name = str(record["Name"]).lstrip("/")
                    state.containers.pop(target, None)
                    if state.container_names.get(name) == target:
                        state.container_names.pop(name, None)
                if remove_volumes and not state.keep_volume_on_delete:
                    mounts = cast(list[JsonObject], record.get("Mounts", []))
                    for mount in mounts:
                        vol_name = str(mount.get("Name", ""))
                        state.volumes.pop(vol_name, None)
            self._send_empty(204)

        def _dispatch(
            self,
            method: str,
            path: str,
            query: dict[str, list[str]],
            body: JsonObject | None,
        ) -> None:
            if not path.startswith("/v1.45/"):
                self._send_json(400, {"message": "unsupported api version"})
                return
            route = path.removeprefix("/v1.45/")
            if method == "GET" and route == "info":
                self._send_json(
                    200,
                    {
                        "OSType": "linux",
                        "Containers": len(state.containers),
                        "CgroupVersion": state.cgroup_version,
                        "CgroupDriver": "systemd",
                    },
                )
                return
            if (
                method == "GET"
                and route.startswith("images/")
                and route.endswith("/json")
            ):
                ref = unquote(route.removeprefix("images/").removesuffix("/json"))
                with state.lock:
                    image = state.images.get(ref)
                if image is None:
                    self._send_json(404, {"message": "image not found"})
                    return
                self._send_json(200, image)
                return
            if method == "POST" and route == "volumes/create":
                if body is None:
                    self._send_json(400, {"message": "missing body"})
                    return
                name = str(body.get("Name", ""))
                volume: JsonObject = {
                    "Name": name,
                    "Driver": str(body.get("Driver", "local")),
                    "Labels": dict(cast(dict[str, str], body.get("Labels", {}))),
                }
                with state.lock:
                    state.volumes[name] = volume
                self._send_json(201, volume)
                return
            if route.startswith("volumes/"):
                name = unquote(route.removeprefix("volumes/"))
                if method == "GET":
                    with state.lock:
                        found_volume = state.volumes.get(name)
                    if found_volume is None:
                        self._send_json(404, {"message": "volume not found"})
                        return
                    self._send_json(200, found_volume)
                    return
                if method == "DELETE":
                    with state.lock:
                        if name not in state.volumes:
                            self._send_json(404, {"message": "volume not found"})
                            return
                        if not state.keep_volume_on_delete:
                            state.volumes.pop(name, None)
                    self._send_empty(204)
                    return
            if method == "POST" and route == "containers/create":
                self._create_container(query, body)
                return
            if method == "GET" and route == "containers/json":
                self._list_containers(query)
                return
            if route.startswith("containers/"):
                remainder = route.removeprefix("containers/")
                if method == "GET" and remainder.endswith("/json"):
                    target = unquote(remainder.removesuffix("/json"))
                    with state.lock:
                        cid = state.container_names.get(target, target)
                        record = state.containers.get(cid)
                        if record is not None and state.on_inspect is not None:
                            state.on_inspect(cid, record)
                    if record is None:
                        self._send_json(404, {"message": "container not found"})
                        return
                    self._send_json(200, record)
                    return
                if (
                    method == "POST"
                    and remainder.endswith("/attach")
                    and state.on_attach is not None
                ):
                    target = remainder.removesuffix("/attach")
                    self.close_connection = True
                    self.connection.settimeout(5)
                    state.on_attach(target, self.connection)
                    return
                if method == "POST" and remainder.endswith("/start"):
                    target = unquote(remainder.removesuffix("/start"))
                    with state.lock:
                        record = state.containers.get(target)
                        if record is None:
                            self._send_json(404, {"message": "container not found"})
                            return
                        st = cast(JsonObject, record["State"])
                        st["Status"] = "running"
                        st["Pid"] = 4242
                        st["StartedAt"] = "2026-12-19T21:00:00Z"
                    self._send_empty(204)
                    return
                if method == "POST" and remainder.endswith("/stop"):
                    target = unquote(remainder.removesuffix("/stop"))
                    with state.lock:
                        record = state.containers.get(target)
                        if record is None:
                            self._send_json(404, {"message": "container not found"})
                            return
                        status_code = state.stop_status
                        if status_code == 204:
                            st = cast(JsonObject, record["State"])
                            st["Status"] = "exited"
                            st["Pid"] = 0
                            st["ExitCode"] = 137
                            st["FinishedAt"] = "2026-12-19T21:00:05Z"
                    self._send_empty(status_code)
                    return
                if method == "DELETE":
                    self._delete_container(remainder, query)
                    return
            self._send_json(404, {"message": "route not found"})

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

        def do_DELETE(self) -> None:
            self._handle("DELETE")

    return Handler


class _ThreadingUnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = False
    block_on_close = True


@dataclass
class FakeEngineServer:
    socket_path: Path
    state: FakeEngineState


@contextmanager
def run_fake_engine(
    state: FakeEngineState | None = None,
) -> Generator[FakeEngineServer, None, None]:
    active_state = FakeEngineState() if state is None else state
    closing = threading.Event()
    with tempfile.TemporaryDirectory(prefix="kd-") as directory:
        socket_path = Path(directory) / "e.sock"
        server = _ThreadingUnixServer(
            str(socket_path),
            _build_handler(active_state, closing),
        )
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        thread.start()
        try:
            yield FakeEngineServer(socket_path=socket_path, state=active_state)
        finally:
            closing.set()
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()
