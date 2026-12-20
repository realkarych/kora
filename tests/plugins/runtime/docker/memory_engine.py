import copy
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import cast

from kora.plugins.runtime.docker.engine import EngineError, validate_container_id
from kora.plugins.runtime.docker.spec import JsonObject


def _empty_objects() -> dict[str, JsonObject]:
    return {}


def _empty_names() -> dict[str, str]:
    return {}


def _empty_events() -> list[tuple[str, str]]:
    return []


def _empty_payloads() -> list[JsonObject]:
    return []


@dataclass
class InMemoryDockerEngine:
    images: dict[str, JsonObject] = field(default_factory=_empty_objects)
    volumes: dict[str, JsonObject] = field(default_factory=_empty_objects)
    containers: dict[str, JsonObject] = field(default_factory=_empty_objects)
    container_names: dict[str, str] = field(default_factory=_empty_names)
    calls: list[tuple[str, str]] = field(default_factory=_empty_events)
    create_payloads: list[JsonObject] = field(default_factory=_empty_payloads)
    on_create: Callable[[str, Mapping[str, object]], None] | None = None
    on_remove: Callable[[str, str], None] | None = None
    on_stop: Callable[[str], None] | None = None
    next_container_id: str | None = None
    started_at_value: str = "2026-12-19T21:00:00.123456789Z"
    finished_at_value: str = "2026-12-19T21:00:05.987654321Z"
    stop_exit_code: int = 137
    stop_oom_killed: bool = False
    null_cap_add: bool = False
    null_binds: bool = False
    keep_container_on_delete: bool = False
    keep_volume_on_delete: bool = False
    fail_create_after_commit: bool = False
    fail_create_before_commit: bool = False

    def add_container_record(
        self,
        container_id: str,
        name: str,
        spec: Mapping[str, object],
        *,
        image_id: str | None = None,
        config_image: object | None = None,
        status: str = "created",
        pid: int = 0,
        started_at: str = "0001-01-01T00:00:00Z",
        finished_at: str = "0001-01-01T00:00:00Z",
        exit_code: int = 0,
        oom_killed: object = False,
        restart_count: int = 0,
    ) -> JsonObject:
        host = copy.deepcopy(dict(cast(JsonObject, spec["HostConfig"])))
        if self.null_cap_add:
            host["CapAdd"] = None
        if self.null_binds:
            host["Binds"] = None
        raw_mounts = host.get("Mounts", [])
        mounts: list[JsonObject] = []
        if isinstance(raw_mounts, list):
            for entry in cast(list[object], raw_mounts):
                if isinstance(entry, dict):
                    item = cast(JsonObject, entry)
                    source = str(item.get("Source", ""))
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
        resolved_config_image = (
            spec.get("Image", "") if config_image is None else config_image
        )
        config: JsonObject = {
            "Image": resolved_config_image,
            "User": spec.get("User", ""),
            "Entrypoint": copy.deepcopy(spec.get("Entrypoint", [])),
            "Labels": dict(cast(dict[str, str], spec.get("Labels", {}))),
        }
        record: JsonObject = {
            "Id": container_id,
            "Name": f"/{name}",
            "Image": image_id if image_id is not None else spec.get("Image", ""),
            "Config": config,
            "HostConfig": host,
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
        self.containers[container_id] = record
        self.container_names[name] = container_id
        return record

    def info(self) -> JsonObject:
        self.calls.append(("info", ""))
        return {"OSType": "linux", "Containers": len(self.containers)}

    def inspect_image(self, image_ref: str) -> JsonObject | None:
        self.calls.append(("inspect_image", image_ref))
        image = self.images.get(image_ref)
        return None if image is None else copy.deepcopy(image)

    def create_volume(self, name: str, labels: Mapping[str, str]) -> JsonObject:
        self.calls.append(("create_volume", name))
        volume: JsonObject = {
            "Name": name,
            "Driver": "local",
            "Labels": dict(labels),
        }
        self.volumes[name] = volume
        return copy.deepcopy(volume)

    def inspect_volume(self, name: str) -> JsonObject | None:
        self.calls.append(("inspect_volume", name))
        volume = self.volumes.get(name)
        return None if volume is None else copy.deepcopy(volume)

    def remove_volume(self, name: str, *, force: bool = True) -> None:
        self.calls.append(("remove_volume", name))
        if not self.keep_volume_on_delete:
            self.volumes.pop(name, None)

    def create_container(self, name: str, spec: Mapping[str, object]) -> JsonObject:
        self.calls.append(("create_container", name))
        self.create_payloads.append(copy.deepcopy(dict(spec)))
        if self.on_create is not None:
            self.on_create(name, spec)
        if self.fail_create_before_commit:
            self.fail_create_before_commit = False
            raise EngineError("timeout", method="POST", endpoint="containers/create")
        image_ref = str(spec.get("Image", ""))
        image = self.images.get(image_ref)
        if image is None:
            raise EngineError(
                "unexpected_status",
                method="POST",
                endpoint="containers/create",
                status=404,
            )
        container_id = (
            self.next_container_id
            if self.next_container_id is not None
            else secrets.token_hex(32)
        )
        self.next_container_id = None
        host = cast(JsonObject, spec.get("HostConfig", {}))
        raw_mounts = host.get("Mounts", [])
        if isinstance(raw_mounts, list):
            for entry in cast(list[object], raw_mounts):
                if isinstance(entry, dict):
                    vol_name = str(cast(JsonObject, entry).get("Source", ""))
                    if vol_name:
                        self.volumes.setdefault(
                            vol_name, {"Name": vol_name, "Driver": "local"}
                        )
        self.add_container_record(
            container_id,
            name,
            spec,
            image_id=str(image.get("Id", image_ref)),
        )
        if self.fail_create_after_commit:
            self.fail_create_after_commit = False
            raise EngineError("timeout", method="POST", endpoint="containers/create")
        return {"Id": container_id, "Warnings": []}

    def inspect_container(self, container_id_or_name: str) -> JsonObject | None:
        self.calls.append(("inspect_container", container_id_or_name))
        cid = self.container_names.get(container_id_or_name, container_id_or_name)
        record = self.containers.get(cid)
        return None if record is None else copy.deepcopy(record)

    def list_containers_by_labels(
        self, labels: Mapping[str, str], *, include_stopped: bool = True
    ) -> list[JsonObject]:
        self.calls.append(("list_containers_by_labels", ""))
        matches: list[JsonObject] = []
        for item in self.containers.values():
            st = cast(JsonObject, item["State"])
            if not include_stopped and st.get("Status") != "running":
                continue
            cfg = cast(JsonObject, item["Config"])
            actual = cast(dict[str, str], cfg.get("Labels", {}))
            if all(actual.get(key) == value for key, value in labels.items()):
                matches.append(
                    {
                        "Id": item["Id"],
                        "Names": [item["Name"]],
                        "Labels": dict(actual),
                        "State": st.get("Status"),
                    }
                )
        return matches

    def start_container(self, container_id: str) -> None:
        validated = validate_container_id(container_id)
        self.calls.append(("start_container", validated))
        record = self.containers.get(validated)
        if record is None:
            raise EngineError(
                "unexpected_status",
                method="POST",
                endpoint=f"containers/{validated}/start",
                status=404,
            )
        st = cast(JsonObject, record["State"])
        st["Status"] = "running"
        st["Pid"] = 4242
        st["StartedAt"] = self.started_at_value

    def stop_container(self, container_id: str, *, timeout_seconds: int = 10) -> None:
        validated = validate_container_id(container_id)
        self.calls.append(("stop_container", validated))
        if self.on_stop is not None:
            self.on_stop(validated)
        record = self.containers.get(validated)
        if record is None:
            raise EngineError(
                "unexpected_status",
                method="POST",
                endpoint=f"containers/{validated}/stop",
                status=404,
            )
        st = cast(JsonObject, record["State"])
        if st.get("Status") == "running":
            st["Status"] = "exited"
            st["Pid"] = 0
            st["ExitCode"] = self.stop_exit_code
            st["OOMKilled"] = self.stop_oom_killed
            st["FinishedAt"] = self.finished_at_value

    def remove_unstarted_container(self, container_id: str) -> None:
        self.calls.append(("remove_unstarted_container", container_id))
        record = self.containers[container_id]
        if cast(JsonObject, record["State"])["Status"] != "created":
            raise EngineError("unexpected_status", status=409)
        if not self.keep_container_on_delete:
            self.containers.pop(container_id)
            self.container_names.pop(str(record["Name"]).lstrip("/"))

    def remove_container_and_volume(self, container_id: str, volume_name: str) -> None:
        validated = validate_container_id(container_id)
        self.calls.append(("remove_container_and_volume", validated))
        if self.on_remove is not None:
            self.on_remove(validated, volume_name)
        record = self.containers.get(validated)
        if record is not None and not self.keep_container_on_delete:
            name = str(record["Name"]).lstrip("/")
            self.containers.pop(validated, None)
            if self.container_names.get(name) == validated:
                self.container_names.pop(name, None)
        if self.inspect_container(validated) is not None:
            raise EngineError(
                "resource_still_present",
                method="GET",
                endpoint=f"containers/{validated}/json",
            )
        if self.inspect_volume(volume_name) is not None:
            self.remove_volume(volume_name, force=True)
        if self.inspect_volume(volume_name) is not None:
            raise EngineError(
                "resource_still_present",
                method="GET",
                endpoint=f"volumes/{volume_name}",
            )
