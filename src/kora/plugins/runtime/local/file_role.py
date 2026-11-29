import asyncio
import os
import socket
import sys
from collections.abc import Callable

from kora.plugins.runtime.local.bound_checkout import BoundCheckoutError
from kora.plugins.runtime.local.file_mutation import mutate, read_body
from kora.plugins.runtime.local.file_role_protocol import (
    MAX_CUTOFF,
    Commit,
    Done,
    EditAction,
    Frame,
    Prepare,
    Prepared,
    ReadAction,
    ReadSize,
    Refused,
    RoleReady,
    TargetReady,
    digest,
    receive,
    record_bytes,
    send,
)
from kora.plugins.runtime.local.workspace_target import (
    AbsentMutationProof,
    ExistingMutationProof,
    TargetAccess,
    WorkspaceTarget,
    WorkspaceTargetError,
    workspace_cwd,
)
from kora.protocols.time import SystemClock
from kora.runner.channels import BoundedChannel, ChannelError, ChannelFailure
from kora.runner.filesystem import FilesystemError


async def exchange(
    channel: BoundedChannel,
    target: WorkspaceTarget,
    cutoff: int,
    check: Callable[[], None],
) -> None:
    ready = RoleReady(version="1", root=target.root)
    await send(channel, cutoff, Frame.READY, ready)
    prepare, _ = await receive(channel, cutoff, Frame.PREPARE, Prepare)
    if prepare.ready != ready or prepare.cutoff != cutoff:
        raise ChannelError(ChannelFailure.MALFORMED)
    action = prepare.action
    outcome: TargetReady | Refused
    try:
        if isinstance(action, ReadAction):
            outcome = TargetReady(target=target.prepare(action.path))
        else:
            access = (
                TargetAccess.EDIT
                if isinstance(action, EditAction)
                else TargetAccess.WRITE
            )
            outcome = TargetReady(target=target.prepare_mutation(action.path, access))
    except WorkspaceTargetError:
        outcome = Refused(code="path")
    prepared = await send(
        channel,
        cutoff,
        Frame.PREPARED,
        Prepared(
            call=prepare.call, action=digest(record_bytes(action)), outcome=outcome
        ),
    )
    if isinstance(outcome, Refused):
        return
    commit, _ = await receive(channel, cutoff, Frame.COMMIT, Commit)
    if commit.call != prepare.call or commit.prepared != prepared:
        raise ChannelError(ChannelFailure.MALFORMED)
    if not isinstance(action, ReadAction):
        if not isinstance(outcome.target, (ExistingMutationProof, AbsentMutationProof)):
            raise ChannelError(ChannelFailure.MALFORMED)
        receipt = mutate(target, outcome.target, action, check)
        await send(channel, cutoff, Frame.DONE, Done(commit=commit, outcome=receipt))
        return
    try:
        body = read_body(target.revalidate(), check)
    except (WorkspaceTargetError, OSError):
        body = Refused(code="stale")
    check()
    await send(
        channel,
        cutoff,
        Frame.DONE,
        Done(
            commit=commit,
            outcome=body if isinstance(body, Refused) else ReadSize(size=len(body)),
        ),
    )
    if not isinstance(body, Refused):
        await channel.write_typed_frame(Frame.READ_BODY, memoryview(body), cutoff)


async def run(endpoint: socket.socket, pwd: str, cutoff: int) -> None:
    clock = SystemClock()
    channel = BoundedChannel(endpoint, clock)

    def check() -> None:
        if clock.monotonic_ns() >= cutoff:
            raise ChannelError(ChannelFailure.DEADLINE)
        try:
            unexpected = endpoint.recv(1, socket.MSG_PEEK)
        except BlockingIOError:
            return
        raise ChannelError(
            ChannelFailure.MALFORMED if unexpected else ChannelFailure.CLOSED
        )

    try:
        check()
        with workspace_cwd(pwd) as checkout:
            target = WorkspaceTarget(checkout, cutoff, clock, check_live=check)
            try:
                await exchange(channel, target, cutoff, check)
            finally:
                target.close()
    finally:
        channel.close()


def main() -> int:
    if (
        len(sys.argv) != 2
        or not 1 <= len(value := sys.argv[1]) <= 20
        or not value.isascii()
        or not value.isdecimal()
    ):
        return 72
    cutoff = int(value)
    if not 0 < cutoff <= MAX_CUTOFF or str(cutoff) != value:
        return 72
    try:
        os.close(1)
        with socket.socket(fileno=0) as endpoint:
            asyncio.run(run(endpoint, os.environ.get("PWD", ""), cutoff))
    except (
        OSError,
        ValueError,
        BoundCheckoutError,
        FilesystemError,
        WorkspaceTargetError,
        ChannelError,
    ):
        return 72
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
