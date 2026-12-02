from dataclasses import dataclass
from typing import cast

from kora.plugins.harness.codex.app_server_rpc import (
    Notification,
    RpcError,
    RpcFailure,
    ServerRequest,
    rpc_integer,
)

COMMAND = "commandExecution"
FILE_CHANGE = "fileChange"
REQUEST_KINDS = {
    "item/commandExecution/requestApproval": COMMAND,
    "item/fileChange/requestApproval": FILE_CHANGE,
}
CORRELATION_FIELDS = {"threadId", "turnId", "itemId", "startedAtMs"}
COMMAND_FIELDS = {
    "kind",
    "command",
    "cwd",
    "environmentId",
    "commandActions",
    "availableDecisions",
    "proposedExecpolicyAmendment",
}
NO_COMMAND_SCOPE = {
    "approvalId",
    "reason",
    "networkApprovalContext",
    "proposedNetworkPolicyAmendments",
}
NO_FILE_SCOPE = {"grantRoot", "reason"}


def _fields(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise RpcError(RpcFailure.SERVER_REQUEST)
    return cast("dict[str, object]", value)


def _optional_list(value: object) -> bool:
    return value is None or isinstance(value, list)


def _command_proposal(value: object) -> bool:
    return value is None or (
        isinstance(value, list)
        and all(isinstance(entry, str) for entry in cast("list[object]", value))
    )


def _change_kind(kind: dict[str, object]) -> bool:
    operation = kind.get("type")
    if operation in ("add", "delete"):
        return kind.keys() == {"type"}
    return (
        operation == "update"
        and kind.keys() == {"type", "move_path"}
        and (kind["move_path"] is None or isinstance(kind["move_path"], str))
    )


def _file_changes(value: object) -> bool:
    if not isinstance(value, list) or not value:
        return False
    for change in cast("list[object]", value):
        fields = _fields(change)
        kind = _fields(fields.get("kind"))
        path = fields.get("path")
        if (
            not isinstance(path, str)
            or not path
            or not isinstance(fields.get("diff"), str)
            or not _change_kind(kind)
        ):
            return False
    return True


@dataclass(frozen=True, repr=False, slots=True)
class _ApprovalItem:
    item_id: str
    kind: str
    command: str | None


class ApprovalTurn:
    def __init__(
        self, thread_id: str, turn_id: str, workspace: str, environment_id: str
    ) -> None:
        self._thread_id = thread_id
        self._turn_id = turn_id
        self._workspace = workspace
        self._environment_id = environment_id
        self._item: _ApprovalItem | None = None

    def _matches_turn(self, params: dict[str, object]) -> bool:
        return (
            params.get("threadId") == self._thread_id
            and params.get("turnId") == self._turn_id
        )

    def observe(self, notification: Notification) -> None:
        if notification.method not in ("item/started", "item/completed"):
            return
        params = _fields(notification.params)
        fields = _fields(params.get("item"))
        kind = fields.get("type")
        if kind not in (COMMAND, FILE_CHANGE):
            return
        item_id = fields.get("id")
        if (
            not isinstance(item_id, str)
            or not item_id
            or not self._matches_turn(params)
        ):
            raise RpcError(RpcFailure.SERVER_REQUEST)
        if notification.method == "item/completed":
            if self._item is not None and self._item.item_id == item_id:
                self._item = None
            return
        if self._item is not None or fields.get("status") != "inProgress":
            raise RpcError(RpcFailure.SERVER_REQUEST)
        command = fields.get("command")
        if kind == COMMAND:
            if not isinstance(command, str) or not command:
                raise RpcError(RpcFailure.SERVER_REQUEST)
            if fields.get("cwd") != self._workspace:
                raise RpcError(RpcFailure.SERVER_REQUEST)
            self._item = _ApprovalItem(item_id, COMMAND, command)
        else:
            if not _file_changes(fields.get("changes")):
                raise RpcError(RpcFailure.SERVER_REQUEST)
            self._item = _ApprovalItem(item_id, FILE_CHANGE, None)

    def match(self, request: ServerRequest) -> None:
        params = request.params
        item = self._item
        if (
            item is None
            or not self._matches_turn(params)
            or params.get("itemId") != item.item_id
            or REQUEST_KINDS.get(request.method) != item.kind
            or ("startedAtMs" in params and not rpc_integer(params["startedAtMs"]))
        ):
            raise RpcError(RpcFailure.SERVER_REQUEST)
        if item.kind == FILE_CHANGE:
            if not self._no_extra_scope(params, NO_FILE_SCOPE, set()):
                raise RpcError(RpcFailure.SERVER_REQUEST)
            return
        if (
            not self._no_extra_scope(params, NO_COMMAND_SCOPE, COMMAND_FIELDS)
            or params.get("kind") != "command"
            or params.get("command") != item.command
            or params.get("cwd") != self._workspace
            or params.get("environmentId") not in (None, self._environment_id)
            or not _optional_list(params.get("commandActions"))
            or not _optional_list(params.get("availableDecisions"))
            or not _command_proposal(params.get("proposedExecpolicyAmendment"))
        ):
            raise RpcError(RpcFailure.SERVER_REQUEST)

    @staticmethod
    def _no_extra_scope(
        params: dict[str, object], null_fields: set[str], other_fields: set[str]
    ) -> bool:
        return params.keys() <= CORRELATION_FIELDS | null_fields | other_fields and all(
            params.get(field) is None for field in null_fields
        )

    def resolve(self, notification: Notification) -> int | None:
        if notification.method != "serverRequest/resolved":
            return None
        params = _fields(notification.params)
        request_id = params.get("requestId")
        if (
            params.keys() != {"threadId", "requestId"}
            or params.get("threadId") != self._thread_id
            or not rpc_integer(request_id)
        ):
            raise RpcError(RpcFailure.SERVER_REQUEST)
        return cast("int", request_id)
