import asyncio
import os
import signal
import sys
import tempfile
from collections.abc import Generator
from dataclasses import replace
from pathlib import Path
from typing import Literal

import pytest
from pydantic import ValidationError

from kora.conformance.capture import Capture, captured
from kora.conformance.common import utc_now
from kora.observability import Level, LoggingSettings
from kora.plugins.runtime.local.command import COMPONENT
from kora.plugins.runtime.local.file_mutation import read_body, write_body
from kora.plugins.runtime.local.file_role_protocol import (
    LIMITS,
    Commit,
    EditAction,
    Frame,
    MutationAction,
    Prepare,
    Prepared,
    Refused,
    Replacement,
    RoleReady,
    TargetReady,
    WriteAction,
    digest,
    receive,
    record_bytes,
    send,
)
from kora.plugins.runtime.local.scoped_file import (
    MutationAdmission,
    MutationAuthority,
    MutationCall,
    MutationEffect,
    MutationObservation,
    NativeFileCall,
    ReadFailure,
    ReadProof,
    ScopedReadError,
)
from kora.plugins.runtime.local.workspace_target import (
    FILE_BYTES,
    AbsentMutationProof,
    ExistingMutationProof,
    MutationTargetProof,
    TargetRefusal,
    WorkspaceTargetError,
)
from kora.protocols.lifetime import new_operation_id
from kora.runner.channels import TYPED_HEADER
from kora.runner.filesystem import filesystem_kind
from tests.plugins.runtime.local.frames_support import StepClock, frame
from tests.plugins.runtime.local.test_scoped_file import (
    MARKER,
    WINDOW_NS,
    ObservedIdentity,
    ReadFixture,
    VerifyBarrier,
    assert_reaped,
    cutoff,
    direct_role,
    endpoint,
    finish_role,
    framed,
    read_fixture,
    saturate,
    write_waiter,
)
from tests.plugins.runtime.local.test_scoped_shell import gate_descriptors
from tests.plugins.runtime.local.test_workspace_target import (
    apfs_aliases,
    checkout_path,
    native_file_key,
    native_names,
    native_spelling_workspace,
)
from tests.support.local_peers import until
from tests.support.local_runtime import prepared

ORIGINAL = b"old workspace bytes"
SENTINEL = "registered-mutation-sentinel"
PRIVATE_BODY = "unrelated-mutation-body"
STDERR = "role-stderr-private"
SETTLED_REFUSAL = MutationObservation(
    True, MutationEffect.REFUSED, None, True, True, None
)


@pytest.fixture
def mutation_diagnostics() -> Generator[Capture]:
    with captured(
        COMPONENT, LoggingSettings(level=Level.DEBUG), "scoped-file", utc_now
    ) as diagnostics:
        diagnostics.scope.register(SENTINEL)
        yield diagnostics


def call(active: ReadFixture, action: MutationAction) -> MutationCall:
    return MutationCall(
        active.attempt,
        active.session,
        NativeFileCall(),
        action,
        cutoff(active.clock),
        MutationAuthority(),
    )


def edit(path: str, *pairs: tuple[str, str]) -> EditAction:
    return EditAction(
        path=path,
        edits=tuple(Replacement(oldText=old, newText=new) for old, new in pairs),
    )


def written(size: int) -> MutationObservation:
    return MutationObservation(True, MutationEffect.APPLIED, size, True, True, None)


def fs_type(path: Path) -> int | str:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        return filesystem_kind(descriptor)
    finally:
        os.close(descriptor)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("original", "edits", "expected"),
    [
        (
            b"\xef\xbb\xbfa\r\nb\r\nc",
            (("a\nb", "x\ry"), ("c", "z\nq")),
            b"\xef\xbb\xbfx\r\ny\r\nz\r\nq",
        ),
        (b"a\r\nb\rc\nd", (("b\rc", "r\ns"),), b"a\r\nr\ns\nd"),
        (b"a\rX\nb", (("X", ""),), b"a\r\n\nb"),
        (b"a\rX\rb", (("X", "u\r\nv"),), b"a\ru\rv\rb"),
        ("é\ny".encode(), (("é", "∑\r÷"),), "∑\n÷\ny".encode()),
        (b"all", (("all", ""),), b""),
        (b"X" + b"." * (FILE_BYTES - 1), (("X", "Y"),), b"Y" + b"." * (FILE_BYTES - 1)),
        (b"x", (("x", "z" * (FILE_BYTES - 1)),), b"z" * (FILE_BYTES - 1)),
        (b"\r\nx", (("x", "z" * (FILE_BYTES - 2)),), b"\r\n" + b"z" * (FILE_BYTES - 2)),
        (
            b"0123456789ABCDEF",
            tuple(
                (char, char.lower() if char.isalpha() else "_")
                for char in "0123456789ABCDEF"
            ),
            b"__________abcdef",
        ),
    ],
)
async def test_scoped_edit_preserves_exact_bytes_and_releases(
    tmp_path: Path,
    mutation_diagnostics: Capture,
    original: bytes,
    edits: tuple[tuple[str, str], ...],
    expected: bytes,
) -> None:
    root = checkout_path(tmp_path.resolve())
    leaf = root / "target"
    leaf.write_bytes(original)
    (root / "alias").symlink_to("target")
    physical = native_file_key(leaf)
    before = gate_descriptors()

    async with read_fixture(root, mutation_diagnostics) as active:
        request = call(active, edit(str(root / "alias"), *edits))
        checked = await active.owner.prepare_mutation(request)
        proof = ExistingMutationProof(lexical="alias", resolved="target", key=physical)
        assert leaf.read_bytes() == original
        result = await active.owner.complete_mutation(
            checked.handle, MutationAdmission(request, proof)
        )
        status = assert_reaped(active.owner.gates[-1], active.reaper)
        occupied = active.owner.occupied

    assert checked.target == proof
    assert result == written(len(expected))
    assert leaf.read_bytes() == expected
    assert native_file_key(leaf) == physical
    assert status == 0
    assert not occupied
    assert gate_descriptors() == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("original", "edits"),
    [
        (b"a", (("missing", "x"),)),
        (b"aaa", (("aa", "unique"),)),
        (b"abc", (("ab", "x"), ("bc", "y"))),
        (b"a", (("a", "b"), ("b", "c"))),
        (b"a\r\n", (("a\n", "a\r"),)),
        (b"z\x00", (("z", "y"),)),
        (b"z\xff", (("z", "y"),)),
        (b"X." + b"O" * (FILE_BYTES - 2), (("X", "YY"),)),
        (b"\r\nx", (("x", "z" * (FILE_BYTES - 1)),)),
    ],
)
async def test_scoped_edit_refuses_invalid_snapshot_or_replacements_before_effect(
    tmp_path: Path,
    mutation_diagnostics: Capture,
    original: bytes,
    edits: tuple[tuple[str, str], ...],
) -> None:
    root = checkout_path(tmp_path.resolve())
    leaf = root / "target"
    leaf.write_bytes(original)

    async with read_fixture(root, mutation_diagnostics) as active:
        request = call(active, edit(leaf.name, *edits))
        checked = await active.owner.prepare_mutation(request)
        result = await active.owner.complete_mutation(
            checked.handle, MutationAdmission(request, ReadProof.INDEPENDENT)
        )
        status = assert_reaped(active.owner.gates[-1], active.reaper)

    assert result == SETTLED_REFUSAL
    assert status == 0
    assert leaf.read_bytes() == original


@pytest.mark.parametrize(
    "edits",
    [
        [],
        [{"oldText": "a", "newText": "b"}] * 17,
        ({"oldText": "", "newText": "x"},),
        ({"oldText": "a", "newText": 1},),
        ({"oldText": "a", "newText": "b", "other": "x"},),
        ({"oldText": "a", "newText": "q\0"},),
        ({"oldText": "a", "newText": "é" * (FILE_BYTES // 2)},),
        ({"oldText": "\ud800", "newText": "b"},),
        {"oldText": "a", "newText": "b"},
    ],
)
def test_scoped_edit_rejects_noncanonical_input(edits: object) -> None:
    raw = {"kind": "edit", "path": "target", "edits": edits}

    with pytest.raises(ValidationError) as failure:
        EditAction.model_validate(raw)

    assert failure.value.error_count() > 0


def test_scoped_edit_action_normalizes_and_owns_immutable_replacements() -> None:
    replacements = [{"oldText": "a\r\nb", "newText": "b\rc"}]

    action = EditAction.model_validate({"path": "target", "edits": replacements})
    replacements[0]["oldText"] = "changed"
    with pytest.raises(ValidationError) as frozen:
        action.edits[0].oldText = "changed"
    with pytest.raises(ValidationError) as legacy:
        EditAction.model_validate({"path": "target", **replacements[0]})

    assert action.edits == (Replacement(oldText="a\nb", newText="b\nc"),)
    assert frozen.value.errors(include_input=False)[0]["type"] == "frozen_instance"
    assert legacy.value.error_count() > 0


@pytest.mark.parametrize(
    "content", ["é" * (FILE_BYTES // 2) + "x", "\x00", "\ud800", 83]
)
def test_scoped_write_refuses_unqualified_content(content: object) -> None:
    raw = {"kind": "write", "path": "target", "content": content}

    with pytest.raises(ValidationError) as failure:
        WriteAction.model_validate(raw)

    assert failure.value.error_count() > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["", "é\r\n", "é" * (FILE_BYTES // 2)])
async def test_scoped_write_overwrites_original_descriptor_without_reading_text(
    tmp_path: Path, mutation_diagnostics: Capture, content: str
) -> None:
    root = checkout_path(tmp_path.resolve())
    leaf = root / "target"
    original = b"\xff\0" * (FILE_BYTES // 2)
    leaf.write_bytes(original)
    physical = native_file_key(leaf)
    expected = content.encode()

    async with read_fixture(root, mutation_diagnostics) as active:
        request = call(active, WriteAction(path=leaf.name, content=content))
        checked = await active.owner.prepare_mutation(request)
        assert leaf.read_bytes() == original
        result = await active.owner.complete_mutation(
            checked.handle, MutationAdmission(request, ReadProof.INDEPENDENT)
        )
        (gate,) = active.owner.gates
        with pytest.raises(ScopedReadError) as spent:
            await active.owner.prepare_mutation(
                replace(request, native_call=NativeFileCall())
            )
        assert spent.value.reason is ReadFailure.REJECTED
        assert active.owner.gates == [gate]
        status = assert_reaped(gate, active.reaper)

    assert checked.target == ExistingMutationProof(
        lexical=leaf.name, resolved=leaf.name, key=physical
    )
    assert result == written(len(expected))
    assert leaf.read_bytes() == expected
    assert native_file_key(leaf) == physical
    assert status == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["", "é\r\n"])
async def test_scoped_write_exclusively_creates_exact_native_name(
    tmp_path: Path, mutation_diagnostics: Capture, content: str
) -> None:
    root = checkout_path(tmp_path.resolve())
    parent = root / "real"
    parent.mkdir()
    (root / "via").symlink_to("real")
    spelling = "Cafe\u0301"
    leaf = parent / spelling
    proof = AbsentMutationProof(
        lexical=f"via/{spelling}",
        resolved=f"real/{spelling}",
        parent=native_file_key(parent),
        leaf=spelling,
    )

    async with read_fixture(root, mutation_diagnostics) as active:
        request = call(active, WriteAction(path=proof.lexical, content=content))
        checked = await active.owner.prepare_mutation(request)
        assert not leaf.exists()
        result = await active.owner.complete_mutation(
            checked.handle, MutationAdmission(request, proof)
        )
        status = assert_reaped(active.owner.gates[-1], active.reaper)

    assert fs_type(root) == ("apfs" if sys.platform == "darwin" else 0xEF53)
    assert result == written(len(content.encode()))
    assert status == 0
    assert checked.target == proof
    assert native_names(parent) == (spelling,)
    assert leaf.read_bytes() == content.encode()


if sys.platform == "darwin":

    @pytest.mark.asyncio
    async def test_scoped_write_refuses_absent_spelling_that_is_an_apfs_alias(
        tmp_path: Path, mutation_diagnostics: Capture
    ) -> None:
        parent = tmp_path.resolve()
        disposable = not apfs_aliases(parent)
        with native_spelling_workspace(parent, disposable) as root:
            leaf = root / "Café"
            leaf.write_bytes(ORIGINAL)
            names = ("café", "Cafe\u0301")
            assert all((root / name).samefile(leaf) for name in names)

            async with read_fixture(root, mutation_diagnostics) as active:
                for name in names:
                    request = call(active, WriteAction(path=name, content=PRIVATE_BODY))
                    with pytest.raises(ScopedReadError) as refused:
                        await active.owner.prepare_mutation(request)
                    assert refused.value.reason is ReadFailure.REFUSED
                    assert assert_reaped(active.owner.gates[-1], active.reaper) == 0

            assert native_names(root) == (leaf.name,)
            assert leaf.read_bytes() == ORIGINAL


@pytest.mark.asyncio
@pytest.mark.host_fixture
async def test_scoped_write_refuses_creation_on_unqualified_native_filesystem(
    mutation_diagnostics: Capture,
) -> None:
    with tempfile.TemporaryDirectory(dir=prepared("small-filesystem")) as directory:
        root = checkout_path(Path(directory).resolve())
        existing = root / "present"
        existing.write_bytes(ORIGINAL)

        async with read_fixture(root, mutation_diagnostics) as active:
            request = call(active, WriteAction(path="absent", content=PRIVATE_BODY))
            with pytest.raises(ScopedReadError) as refused:
                await active.owner.prepare_mutation(request)
            no_create_status = assert_reaped(active.owner.gates[-1], active.reaper)
            overwrite = call(active, WriteAction(path=existing.name, content="new"))
            checked = await active.owner.prepare_mutation(overwrite)
            result = await active.owner.complete_mutation(
                checked.handle, MutationAdmission(overwrite, ReadProof.INDEPENDENT)
            )
            wrote_status = assert_reaped(active.owner.gates[-1], active.reaper)

        assert fs_type(root) == ("hfs" if sys.platform == "darwin" else 0x01021994)
        assert refused.value.reason is ReadFailure.REFUSED
        assert no_create_status == wrote_status == 0
        assert result == written(3)
        assert native_names(root) == (existing.name,)
        assert existing.read_bytes() == b"new"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["missing", "lexical", "resolved", "key", "shape", "call", "operation"]
)
async def test_scoped_mutation_rejects_admission_for_another_target_or_action(
    tmp_path: Path, mutation_diagnostics: Capture, case: str
) -> None:
    root = checkout_path(tmp_path.resolve())
    leaf = root / "target"
    leaf.write_bytes(ORIGINAL)
    physical = native_file_key(leaf)
    fixed = ExistingMutationProof(lexical=leaf.name, resolved=leaf.name, key=physical)
    required: dict[str, MutationTargetProof | None] = {
        "missing": None,
        "lexical": fixed.model_copy(update={"lexical": "elsewhere"}),
        "resolved": fixed.model_copy(update={"resolved": "elsewhere"}),
        "key": fixed.model_copy(update={"key": native_file_key(root)}),
        "shape": AbsentMutationProof(
            lexical=leaf.name,
            resolved=leaf.name,
            parent=native_file_key(root),
            leaf=leaf.name,
        ),
    }

    async with read_fixture(root, mutation_diagnostics) as active:
        request = call(active, WriteAction(path=leaf.name, content=PRIVATE_BODY))
        checked = await active.owner.prepare_mutation(request)
        proof = required.get(case, fixed)
        different = {
            "call": replace(request),
            "operation": replace(request, action=edit(leaf.name, ("old", "new"))),
        }.get(case, request)
        result = await active.owner.complete_mutation(
            checked.handle, MutationAdmission(different, proof)
        )
        with pytest.raises(ScopedReadError) as spent:
            await active.owner.complete_mutation(
                checked.handle, MutationAdmission(request, fixed)
            )
        with pytest.raises(ScopedReadError) as reused:
            await active.owner.prepare_mutation(request)
        status = assert_reaped(active.owner.gates[-1], active.reaper)

    assert checked.target == fixed
    assert result == MutationObservation(
        False, MutationEffect.UNISSUED, None, True, False, ReadFailure.REJECTED
    )
    assert spent.value.reason is reused.value.reason is ReadFailure.REJECTED
    assert status != 0
    assert leaf.read_bytes() == ORIGINAL


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["larger", "hard-link", "dangling", "missing-parent"])
async def test_scoped_write_refuses_unqualified_target_before_commit(
    tmp_path: Path, mutation_diagnostics: Capture, case: str
) -> None:
    root = checkout_path(tmp_path.resolve())
    leaf = root / "target"
    original = (b"a" * (FILE_BYTES + 1)) if case == "larger" else ORIGINAL
    leaf.write_bytes(original)
    argument = leaf.name
    if case == "hard-link":
        os.link(leaf, root / "alias")
    elif case == "dangling":
        (root / "alias").symlink_to("unwritten")
        argument = "alias"
    elif case == "missing-parent":
        argument = "missing/target"
    before = set(native_names(root))

    async with read_fixture(root, mutation_diagnostics) as active:
        request = call(active, WriteAction(path=argument, content=PRIVATE_BODY))
        with pytest.raises(ScopedReadError) as refused:
            await active.owner.prepare_mutation(request)
        status = assert_reaped(active.owner.gates[-1], active.reaper)

    assert refused.value.reason is ReadFailure.REFUSED
    assert status == 0
    assert set(native_names(root)) == before
    assert leaf.read_bytes() == original


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["replace", "modified", "hard-link", "occupied", "parent"]
)
async def test_scoped_write_refuses_change_after_preparation(
    tmp_path: Path,
    mutation_diagnostics: Capture,
    case: Literal["replace", "modified", "hard-link", "occupied", "parent"],
) -> None:
    root = checkout_path(tmp_path.resolve())
    parent = root / "directory"
    parent.mkdir()
    leaf = parent / "target"
    if case not in ("occupied", "parent"):
        leaf.write_bytes(ORIGINAL)

    async with read_fixture(root, mutation_diagnostics) as active:
        request = call(
            active, WriteAction(path="directory/target", content=PRIVATE_BODY)
        )
        checked = await active.owner.prepare_mutation(request)
        retained_parent, retained_leaf = parent, leaf
        match case:
            case "replace":
                retained_leaf = leaf.with_name("original")
                leaf.rename(retained_leaf)
                leaf.write_bytes(ORIGINAL)
            case "modified":
                leaf.write_bytes(ORIGINAL + b" changed")
            case "hard-link":
                retained_leaf = leaf.with_name("alias")
                os.link(leaf, retained_leaf)
            case "occupied":
                leaf.write_bytes(ORIGINAL)
            case "parent":
                retained_parent = parent.with_name("original")
                parent.rename(retained_parent)
                retained_leaf = retained_parent / leaf.name
                parent.mkdir()
        parents = (parent, retained_parent)
        leaves = (leaf, retained_leaf)
        expected_parents = tuple(
            (native_file_key(path), set(native_names(path))) for path in parents
        )
        expected_leaves = tuple(
            (native_file_key(path), path.read_bytes()) if path.exists() else None
            for path in leaves
        )
        result = await active.owner.complete_mutation(
            checked.handle, MutationAdmission(request, checked.target)
        )
        status = assert_reaped(active.owner.gates[-1], active.reaper)

    assert result == SETTLED_REFUSAL
    assert status == 0
    assert expected_parents == tuple(
        (native_file_key(path), set(native_names(path))) for path in parents
    )
    assert expected_leaves == tuple(
        (native_file_key(path), path.read_bytes()) if path.exists() else None
        for path in leaves
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", [ReadFailure.STOPPED, ReadFailure.EXPIRED])
async def test_scoped_write_fences_stop_and_cutoff_before_commit(
    tmp_path: Path, mutation_diagnostics: Capture, cause: ReadFailure
) -> None:
    root = checkout_path(tmp_path.resolve())
    leaf = root / "target"
    leaf.write_bytes(ORIGINAL)
    barrier = VerifyBarrier(2)
    clock = StepClock()
    before = gate_descriptors()

    async with read_fixture(
        root, mutation_diagnostics, barrier=barrier, clock=clock
    ) as active:
        request = call(active, WriteAction(path=leaf.name, content=PRIVATE_BODY))
        checked = await active.owner.prepare_mutation(request)
        completing = asyncio.create_task(
            active.owner.complete_mutation(
                checked.handle, MutationAdmission(request, ReadProof.INDEPENDENT)
            )
        )
        await asyncio.wait_for(barrier.passed.wait(), WINDOW_NS / 1_000_000_000)
        try:
            assert not checked.handle.observe().issued
            if cause is ReadFailure.STOPPED:
                active.owner.stop()
            else:
                clock.advance(request.cutoff_ns - clock.monotonic_ns())
            await until(lambda: checked.handle.observe().failure is cause)
        finally:
            barrier.proceed.set()
        result = await completing
        assert await active.owner.settle(cutoff(clock))
        status = assert_reaped(active.owner.gates[-1], active.reaper)

    assert result.effect is MutationEffect.UNISSUED
    assert result.failure is cause
    assert not result.delivered
    assert checked.handle.observe().released
    assert status != 0
    assert leaf.read_bytes() == ORIGINAL
    assert gate_descriptors() == before


PARTIAL_WRITE = """
import resource
import signal
import sys
from kora.plugins.runtime.local.file_role import main

bound = int(sys.argv[1])
resource.setrlimit(resource.RLIMIT_FSIZE, (bound, bound))
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
sys.argv = ["file_role", sys.argv[-1]]
raise SystemExit(main())
"""


@pytest.mark.asyncio
async def test_scoped_write_preserves_unknown_after_native_partial_effect_and_release(
    tmp_path: Path, mutation_diagnostics: Capture
) -> None:
    root = checkout_path(tmp_path.resolve())
    leaf = root / "target"
    leaf.write_bytes(ORIGINAL)
    physical = native_file_key(leaf)
    amount = 2048
    limit = amount // 2
    content = "p" * amount
    before = gate_descriptors()

    async with read_fixture(
        root, mutation_diagnostics, peer=("-c", PARTIAL_WRITE, str(limit))
    ) as active:
        request = call(active, WriteAction(path=leaf.name, content=content))
        checked = await active.owner.prepare_mutation(request)
        result = await active.owner.complete_mutation(
            checked.handle, MutationAdmission(request, ReadProof.INDEPENDENT)
        )
        (gate,) = active.owner.gates
        with pytest.raises(ScopedReadError) as retry:
            await active.owner.prepare_mutation(request)
        assert active.owner.gates == [gate]
        status = assert_reaped(gate, active.reaper)

    assert result == MutationObservation(
        True, MutationEffect.UNKNOWN, None, True, False, ReadFailure.LOST
    )
    assert retry.value.reason is ReadFailure.REJECTED
    assert status != 0
    assert leaf.read_bytes() == content[:limit].encode()
    assert native_file_key(leaf) == physical
    assert gate_descriptors() == before


MUTATION_PEER = """
import asyncio
import os
import socket
import sys
from pathlib import Path

from kora.plugins.runtime.local.file_mutation import mutate
from kora.plugins.runtime.local.file_role_protocol import (
    Commit, Done, EditRefused, Frame, Prepare, Prepared, RoleReady, TargetReady, digest,
    receive, record_bytes, send,
)
from kora.plugins.runtime.local.workspace_target import (
    TargetAccess, WorkspaceTarget, workspace_cwd,
)
from kora.protocols.time import SystemClock
from kora.runner.channels import BoundedChannel

async def exchange(channel, cutoff, case):
    with workspace_cwd(os.environ["PWD"]) as checkout:
        target = WorkspaceTarget(checkout, cutoff, SystemClock())
        try:
            ready = RoleReady(version="1", root=target.root)
            await send(channel, cutoff, Frame.READY, ready)
            prepare, _ = await receive(channel, cutoff, Frame.PREPARE, Prepare)
            proof = target.prepare_mutation(prepare.action.path, TargetAccess.WRITE)
            prepared = await send(
                channel, cutoff, Frame.PREPARED,
                Prepared(call=prepare.call, action=digest(record_bytes(prepare.action)),
                         outcome=TargetReady(target=proof)),
            )
            if case == "partial-commit":
                await asyncio.Event().wait()
            commit, _ = await receive(channel, cutoff, Frame.COMMIT, Commit)
            assert commit.call == prepare.call and commit.prepared == prepared
            receipt = mutate(target, proof, prepare.action, lambda: None)
            assert receipt.kind == "written"
            done = Done(commit=commit, outcome=receipt)
            if case == "missing":
                return
            if case == "wrong-count":
                done = Done(commit=commit, outcome=receipt.model_copy(
                    update={"size": receipt.size - 1},
                ))
            elif case == "wrong-challenge":
                foreign = commit.model_copy(update={"challenge": prepare.call.nonce})
                done = Done(commit=foreign, outcome=receipt)
            elif case == "foreign-refusal":
                done = Done(commit=commit, outcome=EditRefused())
            elif case == "malformed":
                await channel.write_typed_frame(Frame.DONE, b"{", cutoff)
                return
            await send(channel, cutoff, Frame.DONE, done)
            if case == "extra-output":
                await channel.write_typed_frame(Frame.READ_BODY, b"x", cutoff)
            if case == "unexpected-exit":
                raise SystemExit(37)
            if case == "hold":
                Path("receipt-sent").touch()
                await channel.expect_eof(cutoff)
        finally:
            target.close()

case, secret, stderr, value = sys.argv[1:]
os.close(1)
os.write(2, (secret + "|" + stderr).encode())
clock = SystemClock()
endpoint = socket.socket(fileno=0)
channel = BoundedChannel(endpoint, clock)
try:
    asyncio.run(exchange(channel, int(value), case))
finally:
    channel.close()
"""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "effect"),
    [
        ("missing", MutationEffect.UNKNOWN),
        ("wrong-count", MutationEffect.UNKNOWN),
        ("wrong-challenge", MutationEffect.UNKNOWN),
        ("malformed", MutationEffect.UNKNOWN),
        ("foreign-refusal", MutationEffect.UNKNOWN),
        ("extra-output", MutationEffect.APPLIED),
        ("unexpected-exit", MutationEffect.APPLIED),
    ],
)
async def test_scoped_write_validates_receipt_independently_of_delivery_and_release(
    tmp_path: Path, mutation_diagnostics: Capture, case: str, effect: MutationEffect
) -> None:
    root = checkout_path(tmp_path.resolve())
    leaf = root / "target"
    leaf.write_bytes(ORIGINAL)
    content = f"{SENTINEL} {PRIVATE_BODY}"
    size = len(content.encode()) if effect is MutationEffect.APPLIED else None
    before = gate_descriptors()

    async with read_fixture(
        root, mutation_diagnostics, peer=("-c", MUTATION_PEER, case, SENTINEL, STDERR)
    ) as active:
        request = call(active, WriteAction(path=leaf.name, content=content))
        checked = await active.owner.prepare_mutation(request)
        result = await active.owner.complete_mutation(
            checked.handle, MutationAdmission(request, ReadProof.INDEPENDENT)
        )
        (gate,) = active.owner.gates
        if case == "missing":
            with pytest.raises(ScopedReadError) as retry:
                await active.owner.prepare_mutation(request)
            assert retry.value.reason is ReadFailure.REJECTED
            assert active.owner.gates == [gate]
        status = assert_reaped(gate, active.reaper)
    after = gate_descriptors()
    records = mutation_diagnostics.finish()

    assert result == MutationObservation(
        True, effect, size, True, False, ReadFailure.LOST
    )
    assert observations(records) == [("WARNING", "lost", True, True, effect)]
    assert all(
        snippet not in str(records)
        for snippet in (MARKER, SENTINEL, PRIVATE_BODY, STDERR, str(root))
    )
    assert leaf.read_bytes() == content.encode()
    if case == "unexpected-exit":
        assert status == 37
    assert after == before


def observations(
    records: list[dict[str, object]],
) -> list[tuple[object, object, object, object, object]]:
    return [
        (
            row.get("level"),
            row.get("outcome"),
            row.get("issued"),
            row.get("released"),
            row.get("effect"),
        )
        for row in records
        if row.get("event") == "runtime.local.scoped_file"
    ]


@pytest.mark.asyncio
async def test_scoped_write_retains_verified_effect_through_late_stop_and_cleanup(
    tmp_path: Path, mutation_diagnostics: Capture
) -> None:
    root = checkout_path(tmp_path.resolve())
    leaf = root / "target"
    leaf.write_bytes(ORIGINAL)
    before = gate_descriptors()
    expected = PRIVATE_BODY.encode()

    async with read_fixture(
        root, mutation_diagnostics, peer=("-c", MUTATION_PEER, "hold", SENTINEL, STDERR)
    ) as active:
        request = call(active, WriteAction(path=leaf.name, content=PRIVATE_BODY))
        checked = await active.owner.prepare_mutation(request)
        completing = asyncio.create_task(
            active.owner.complete_mutation(
                checked.handle, MutationAdmission(request, ReadProof.INDEPENDENT)
            )
        )
        await until(lambda: checked.handle.observe().effect is MutationEffect.APPLIED)
        while_owned = checked.handle.observe()
        still_running = active.owner.occupied and not completing.done()
        with pytest.raises(ScopedReadError) as busy:
            await active.owner.prepare(active.call(leaf.name))
        active.owner.stop()
        result = await completing
        status = assert_reaped(active.owner.gates[-1], active.reaper)

    assert still_running
    assert busy.value.reason is ReadFailure.BUSY
    assert while_owned == MutationObservation(
        True, MutationEffect.APPLIED, len(expected), False, False, None
    )
    assert result == MutationObservation(
        True, MutationEffect.APPLIED, len(expected), True, False, ReadFailure.STOPPED
    )
    assert status != 0
    assert leaf.read_bytes() == expected
    assert gate_descriptors() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [0, 1])
async def test_scoped_mutation_prepare_bounds_full_frame_before_reading(
    tmp_path: Path, mutation_diagnostics: Capture, extra: int
) -> None:
    root = checkout_path(tmp_path.resolve())
    leaf = root / "target"
    original = b"old\xff\0"
    leaf.write_bytes(original)

    async with read_fixture(root, mutation_diagnostics) as active:
        async with direct_role(active) as (gate, channel, owned, deadline):
            cutoff_ns = owned.call.cutoff_ns
            ready, _ = await receive(channel, cutoff_ns, Frame.READY, RoleReady)
            prepare = Prepare(
                call=owned.correlation,
                ready=ready,
                action=edit(leaf.name, ("old", "new")),
                cutoff=deadline,
            )
            payload = record_bytes(prepare)
            padded = payload.ljust(65536 + extra, b" ")
            if extra:
                header = frame(Frame.PREPARE, padded)[: TYPED_HEADER.size]
                await asyncio.get_running_loop().sock_sendall(endpoint(channel), header)
                await channel.expect_eof(cutoff_ns)
            else:
                await channel.write_typed_frame(Frame.PREPARE, padded, cutoff_ns)
                prepared_result, _ = await receive(
                    channel, cutoff_ns, Frame.PREPARED, Prepared
                )
                proof = ExistingMutationProof(
                    lexical=leaf.name, resolved=leaf.name, key=native_file_key(leaf)
                )
                assert prepared_result.outcome == TargetReady(target=proof)
                await send(
                    channel,
                    cutoff_ns,
                    Frame.COMMIT,
                    Commit(
                        call=owned.correlation,
                        prepared=digest(b"unmatched"),
                        challenge=new_operation_id(),
                    ),
                )
            status = await finish_role(gate, active)

    assert LIMITS[Frame.PREPARE] == 65536
    assert len(padded) == LIMITS[Frame.PREPARE] + extra
    assert status == 72
    assert leaf.read_bytes() == original


@pytest.mark.parametrize("size", [15, 16])
def test_scoped_edit_read_limit_includes_the_native_eof_read(
    tmp_path: Path, size: int
) -> None:
    leaf = tmp_path / "target"
    original = b"x" * size
    leaf.write_bytes(original)
    offsets: list[int] = []

    def read_one(fd: int, maximum: int, offset: int) -> bytes:
        offsets.append(offset)
        return os.pread(fd, min(1, maximum), offset)

    with leaf.open("rb") as opened:
        result = read_body(opened.fileno(), lambda: None, read_one)

    assert offsets == list(range(16))
    if size == 15:
        assert result == bytearray(original)
    else:
        assert result == Refused(code="overflow")
    assert leaf.read_bytes() == original


@pytest.mark.parametrize("size", [16, 17])
def test_scoped_mutation_bounds_native_short_writes(tmp_path: Path, size: int) -> None:
    leaf = tmp_path / "target"
    source = b"p" * size
    offsets: list[int] = []

    def write_one(fd: int, pending: memoryview, offset: int) -> int:
        offsets.append(offset)
        return os.pwrite(fd, pending[:1], offset)

    with leaf.open("wb") as opened:
        if size == 16:
            actual = write_body(opened.fileno(), source, lambda: None, write_one)
            assert actual == size
        else:
            with pytest.raises(WorkspaceTargetError) as failure:
                write_body(opened.fileno(), source, lambda: None, write_one)
            assert failure.value.reason is TargetRefusal.UNAVAILABLE

    assert offsets == list(range(16))
    assert leaf.read_bytes() == source[:16]


@pytest.mark.asyncio
async def test_scoped_write_does_not_mark_incomplete_commit_as_issued(
    tmp_path: Path, mutation_diagnostics: Capture
) -> None:
    root = checkout_path(tmp_path.resolve())
    leaf = root / "target"
    leaf.write_bytes(ORIGINAL)

    async with read_fixture(
        root,
        mutation_diagnostics,
        peer=("-c", MUTATION_PEER, "partial-commit", SENTINEL, STDERR),
    ) as active:
        guarded = 0
        buffered = 0

        def current() -> bool:
            nonlocal guarded, buffered
            owner = active.owner.observe_operation()
            if owner is not None and owner.commit is not None and not owner.issued:
                channel = framed(active.owner.gates[-1])
                if getattr(channel, "_writing", None):
                    guarded += 1
                    if guarded == 2:
                        buffered = saturate(channel)
            return True

        class CommitAuthority(MutationAuthority):
            @property
            def current(self) -> bool:
                return current() and super().current

        request = replace(
            call(active, WriteAction(path=leaf.name, content=PRIVATE_BODY)),
            authority=CommitAuthority(),
        )
        checked = await active.owner.prepare_mutation(request)
        gate = active.owner.gates[-1]
        channel = framed(gate)
        completing = asyncio.create_task(
            active.owner.complete_mutation(
                checked.handle, MutationAdmission(request, ReadProof.INDEPENDENT)
            )
        )
        await until(lambda: write_waiter(channel) is not None)
        while_pending = checked.handle.observe()
        active.owner.stop()
        result = await completing
        status = assert_reaped(gate, active.reaper)

    assert guarded == 2
    assert buffered > 0
    assert while_pending == MutationObservation(
        False, MutationEffect.UNISSUED, None, False, False, None
    )
    assert result == MutationObservation(
        False, MutationEffect.UNISSUED, None, True, False, ReadFailure.STOPPED
    )
    assert status != 0
    assert channel.closed
    assert leaf.read_bytes() == ORIGINAL


HOLD_REVALIDATION = """
import os
import signal
import sys
from pathlib import Path

from kora.plugins.runtime.local.file_role import main

root = os.stat(".")
visits = 0

def audited_walk(event, args):
    global visits
    if event != "os.scandir" or not isinstance(args[0], int):
        return
    directory = os.fstat(args[0])
    if (directory.st_dev, directory.st_ino) != (root.st_dev, root.st_ino):
        return
    visits += 1
    if visits == 2:
        Path("held-revalidation").touch()
        signal.raise_signal(signal.SIGSTOP)

signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
sys.addaudithook(audited_walk)
sys.argv = ["file_role", sys.argv[-1]]
raise SystemExit(main())
"""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cause",
    [
        pytest.param(ReadFailure.LOST, id="revocation"),
        pytest.param(ReadFailure.STOPPED, id="prior-cancellation"),
        pytest.param(ReadFailure.EXPIRED, id="prior-cutoff"),
    ],
)
async def test_scoped_write_revokes_issued_authority_during_installed_revalidation(
    tmp_path: Path, mutation_diagnostics: Capture, cause: ReadFailure
) -> None:
    root = checkout_path(tmp_path.resolve())
    leaf = root / "target"
    leaf.write_bytes(ORIGINAL)
    physical = native_file_key(leaf)
    held = root / "held-revalidation"
    clock = StepClock()
    before = gate_descriptors()

    async with read_fixture(
        root, mutation_diagnostics, clock=clock, peer=("-c", HOLD_REVALIDATION)
    ) as active:
        request = call(active, WriteAction(path=leaf.name, content=PRIVATE_BODY))
        checked = await active.owner.prepare_mutation(request)
        (gate,) = active.owner.gates
        registration = gate.registration
        assert registration is not None
        pid = registration.process.pid
        completing = asyncio.create_task(
            active.owner.complete_mutation(
                checked.handle, MutationAdmission(request, ReadProof.INDEPENDENT)
            )
        )
        await until(held.exists)
        try:
            stopped, status = await asyncio.to_thread(os.waitpid, pid, os.WUNTRACED)
            assert stopped == pid
            assert os.WIFSTOPPED(status)
            channel = framed(gate)
            assert checked.handle.observe().issued
            assert not channel.closed
            if cause is ReadFailure.STOPPED:
                assert completing.cancel()
            elif cause is ReadFailure.EXPIRED:
                clock.advance(request.cutoff_ns - clock.monotonic_ns())
                assert clock.monotonic_ns() == request.cutoff_ns
            request.authority.revoke()
            assert checked.handle.observe().failure is cause
            assert channel.closed
            assert not completing.done()
        finally:
            os.kill(pid, signal.SIGCONT)
        if cause is ReadFailure.STOPPED:
            with pytest.raises(asyncio.CancelledError):
                await completing
            assert await active.owner.settle(cutoff(clock))
            result = checked.handle.observe()
        else:
            result = await completing
        with pytest.raises(ScopedReadError) as refused:
            await active.owner.prepare_mutation(
                replace(request, native_call=NativeFileCall())
            )
        status = assert_reaped(gate, active.reaper)
        busy = active.owner.occupied

    assert result == MutationObservation(
        True, MutationEffect.UNKNOWN, None, True, False, cause
    )
    assert refused.value.reason is ReadFailure.REJECTED
    assert status == 72
    assert not busy
    assert active.owner.gates == [gate]
    assert native_file_key(leaf) == physical
    assert leaf.read_bytes() == ORIGINAL
    assert gate_descriptors() == before


@pytest.mark.asyncio
async def test_scoped_write_returns_verified_effect_with_original_cleanup_unresolved(
    tmp_path: Path, mutation_diagnostics: Capture
) -> None:
    root = checkout_path(tmp_path.resolve())
    leaf = root / "target"
    leaf.write_bytes(ORIGINAL)
    physical = native_file_key(leaf)
    expected = PRIVATE_BODY.encode()
    identities = ObservedIdentity()
    before = gate_descriptors()

    async with read_fixture(
        root,
        mutation_diagnostics,
        identities=identities,
        peer=("-c", MUTATION_PEER, "hold", SENTINEL, STDERR),
    ) as active:
        request = call(active, WriteAction(path=leaf.name, content=PRIVATE_BODY))
        checked = await active.owner.prepare_mutation(request)
        (gate,) = active.owner.gates
        registration = gate.registration
        assert registration is not None
        pid = registration.process.pid
        completing = asyncio.create_task(
            active.owner.complete_mutation(
                checked.handle, MutationAdmission(request, ReadProof.INDEPENDENT)
            )
        )
        await until(lambda: checked.handle.observe().effect is MutationEffect.APPLIED)
        os.kill(pid, signal.SIGSTOP)
        try:
            stopped, status = await asyncio.to_thread(os.waitpid, pid, os.WUNTRACED)
            assert stopped == pid
            assert os.WIFSTOPPED(status)
            identities.pin(registration)
            identities.mode = "mismatch"
            request.authority.revoke()
            result = await completing
            held = active.owner.observe_operation()
            assert held is not None
            assert held.gate is gate
            assert active.owner.occupied
            assert not gate.closed
            assert gate.returncode is None
            with pytest.raises(ScopedReadError) as busy:
                await active.owner.prepare(active.call(leaf.name))
            assert leaf.read_bytes() == expected
        finally:
            identities.mode = "native"
            os.kill(pid, signal.SIGCONT)
        closed = await active.owner.settle(cutoff(active.clock))
        assert_reaped(gate, active.reaper)

    assert result == MutationObservation(
        True, MutationEffect.APPLIED, len(expected), False, False, ReadFailure.LOST
    )
    assert busy.value.reason is ReadFailure.BUSY
    assert closed
    assert checked.handle.observe() == replace(result, released=True)
    assert active.owner.gates == [gate]
    assert active.reaper.receipts == [pid]
    assert native_file_key(leaf) == physical
    assert leaf.read_bytes() == expected
    assert gate_descriptors() == before
