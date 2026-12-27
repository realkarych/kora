import asyncio
import json
import os
import subprocess
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from kora.conformance.capture import Capture
from kora.executor.launcher import LaunchSpec, ProcessLauncher, StepOutcome
from kora.ir.vcs_ref import VcsRef
from kora.plugins.vcs.git import GitHeadReader
from kora.plugins.vcs.git.local_candidate import (
    MAX_FILE_BYTES,
    LocalCandidateError,
    LocalCandidateRepository,
)
from tests.plugins.vcs.git_support import (
    GIT,
    REPO,
    World,
    git,
    make_world,
    seeded_environment,
)
from tests.plugins.vcs.launchers import RecordingLauncher

RUN = "01JBCDEFGHJKMNPQRSTVWXYZ01"
BRANCH = f"kora/review/{RUN}"
REF = "refs/heads/" + BRANCH
TARGET = "keep/old.txt"
EDIT = b"new\nlast line"


@pytest.fixture
def project(tmp_path: Path, kora_capture: Capture) -> World:
    return make_world(tmp_path, kora_capture)


def repository(
    project: World, *, path: str = TARGET, base: str | None = None
) -> LocalCandidateRepository:
    return LocalCandidateRepository(
        repo=REPO,
        directory=project.remote,
        base_commit=project.base if base is None else base,
        path=path,
        search_path=os.get_exec_path(),
    )


def read(project: World, *args: str) -> bytes:
    result = subprocess.run(
        [GIT, *args],
        cwd=project.remote,
        env=seeded_environment(project.home),
        capture_output=True,
        timeout=10,
        check=True,
    )
    return result.stdout


def refs(project: World) -> bytes:
    return read(project, "for-each-ref", "--format=%(refname) %(objectname)")


@pytest.mark.asyncio
async def test_only_the_verified_file_reaches_a_local_commit_readable_by_inbox(
    project: World,
) -> None:
    writer = repository(project)
    reader = GitHeadReader.for_repositories(
        {REPO: str(project.remote)}, os.get_exec_path()
    )
    state = refs(project)
    developer = git(project.home, "show-ref", cwd=project.seed)
    configuration = (project.remote / "config").read_bytes()
    recorded = RecordingLauncher()
    writer.launcher = recorded

    original = await writer.read_original()
    before_verification = refs(project)
    saved = await writer.commit_verified(RUN, original, EDIT)
    head = await reader.head_sha(saved.ref, project.context())
    replay = await repository(project).commit_verified(RUN, original, EDIT)

    assert state == before_verification
    assert original.content == b"old\n"
    assert (
        original.blob_sha
        == read(project, "rev-parse", f"{project.base}:{TARGET}").decode().strip()
    )
    assert (
        saved.original_sha256 == original.sha256 == sha256(original.content).hexdigest()
    )
    assert saved.replacement_sha256 == sha256(EDIT).hexdigest()
    assert saved.diff_sha256 == sha256(saved.diff).hexdigest()
    assert replay == saved
    ref = saved.ref
    assert VcsRef.model_validate_json(ref.model_dump_json()) == ref
    assert ref.repo == REPO
    assert ref.branch == BRANCH
    assert ref.pushed_by.kind == "local_service"
    assert ref.commit == head
    assert ref.base_commit == project.base
    assert ref.changed_paths == (TARGET,)
    assert (
        read(project, "rev-list", "--parents", "-1", head)
        == f"{head} {project.base}\n".encode()
    )
    assert read(project, "show", f"{head}:{TARGET}") == EDIT
    assert (
        read(project, "diff", "--name-only", project.base, head)
        == f"{TARGET}\n".encode()
    )
    assert read(project, "diff", "--full-index", project.base, head) == saved.diff
    assert (
        read(project, "diff", "--shortstat", project.base, head).decode().strip()
        == ref.diff_stat
    )
    assert refs(project).splitlines() == sorted(
        [*state.splitlines(), f"{REF} {head}".encode()]
    )
    assert git(project.home, "show-ref", cwd=project.seed) == developer
    assert git(project.home, "status", "--porcelain", cwd=project.seed) == ""
    assert (project.remote / "config").read_bytes() == configuration
    assert not (project.remote / "index").exists()
    assert all(not spec.cwd.exists() for spec in recorded.specs)


@pytest.mark.asyncio
async def test_no_hooks_filters_ambient_git_or_replace_refs(project: World) -> None:
    blob = read(project, "rev-parse", f"{project.base}:{TARGET}").decode().strip()
    substitute = read(project, "rev-parse", f"{project.base}:a.txt").decode().strip()
    git(project.home, "replace", blob, substitute, cwd=project.remote)
    substituted = read(project, "cat-file", "blob", blob)
    marker = project.root / "ran"
    trap = project.root / "trap"
    trap.write_text(f"#!/bin/sh\n/usr/bin/touch '{marker}'\nexit 1\n")
    trap.chmod(0o700)
    hooks = project.remote / "hooks"
    hooks.mkdir(exist_ok=True)
    (hooks / "reference-transaction").symlink_to(trap)
    for key in (
        "core.fsmonitor",
        "diff.external",
        "diff.trap.textconv",
        "filter.trap.clean",
        "filter.trap.smudge",
        "filter.trap.process",
        "credential.helper",
        "gpg.program",
    ):
        git(project.home, "config", key, str(trap), cwd=project.remote)
    git(project.home, "config", "commit.gpgSign", "true", cwd=project.remote)
    (project.remote / "info").mkdir(exist_ok=True)
    (project.remote / "info/attributes").write_text("* filter=trap diff=trap\n")
    writer = repository(project)
    recorder = RecordingLauncher()
    writer.launcher = recorder

    original = await writer.read_original()
    result = await writer.commit_verified(RUN, original, EDIT)

    assert not marker.exists()
    assert substituted == b"alpha\n"
    assert original.content == b"old\n"
    assert b"+new\n" in result.diff
    assert all(spec.env["GIT_ALLOW_PROTOCOL"] == "" for spec in recorder.specs)
    assert all("GITHUB_TOKEN" not in spec.env for spec in recorder.specs)
    assert all("GIT_DIR" not in spec.env for spec in recorder.specs)


class LostReply:
    async def run(self, spec: LaunchSpec) -> StepOutcome:
        outcome = await ProcessLauncher().run(spec)
        if "update-ref" in spec.argv and outcome.succeeded:
            raise OSError("lost reply")
        return outcome


@pytest.mark.asyncio
async def test_recover_after_losing_the_create_reply_without_rewriting(
    project: World,
) -> None:
    writer = repository(project)
    original = await writer.read_original()
    writer.launcher = LostReply()
    recovered = repository(project)
    recorded = RecordingLauncher()
    recovered.launcher = recorded

    with pytest.raises(LocalCandidateError):
        await writer.commit_verified(RUN, original, EDIT)
    before_retry = refs(project)
    result = await recovered.commit_verified(RUN, original, EDIT)

    assert f"{REF} {result.ref.commit}\n".encode() in before_retry
    assert refs(project) == before_retry
    assert not any("update-ref" in spec.argv for spec in recorded.specs)


@pytest.mark.asyncio
async def test_moved_branch_and_conflicting_replay_are_never_overwritten(
    project: World,
) -> None:
    writer = repository(project)
    original = await writer.read_original()
    saved = await writer.commit_verified(RUN, original, EDIT)

    with pytest.raises(LocalCandidateError, match="candidate_moved"):
        await writer.commit_verified(RUN, original, b"other\n")
    before_move = read(project, "rev-parse", REF)
    git(project.home, "update-ref", REF, project.base, cwd=project.remote)
    with pytest.raises(LocalCandidateError, match="candidate_moved"):
        await writer.commit_verified(RUN, original, EDIT)

    assert before_move == f"{saved.ref.commit}\n".encode()
    assert read(project, "rev-parse", REF) == f"{project.base}\n".encode()


@pytest.mark.parametrize("target", ["refs/heads/main", "refs/heads/missing"])
@pytest.mark.asyncio
async def test_refuse_even_dangling_symbolic_review_ref(
    project: World, target: str
) -> None:
    writer = repository(project)
    original = await writer.read_original()
    git(project.home, "symbolic-ref", REF, target, cwd=project.remote)

    with pytest.raises(LocalCandidateError):
        await writer.commit_verified(RUN, original, EDIT)

    assert read(project, "symbolic-ref", REF) == f"{target}\n".encode()
    assert read(project, "rev-parse", "main") == f"{project.base}\n".encode()


class BeforeCreate:
    def __init__(self) -> None:
        self.ready: asyncio.Future[Path] = asyncio.Future()
        self.release = asyncio.Event()

    async def run(self, spec: LaunchSpec) -> StepOutcome:
        if "update-ref" in spec.argv:
            self.ready.set_result(spec.cwd)
            await self.release.wait()
        return await ProcessLauncher().run(spec)


@pytest.mark.asyncio
async def test_cancel_before_creation_removes_the_temporary_index(
    project: World,
) -> None:
    writer = repository(project)
    original = await writer.read_original()
    before = refs(project)
    paused = BeforeCreate()
    writer.launcher = paused

    async with asyncio.timeout(15):
        task = asyncio.create_task(writer.commit_verified(RUN, original, EDIT))
        try:
            home = await paused.ready
            had_index = (home / "private.git/index").is_file()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    assert had_index
    assert not home.exists()
    assert refs(project) == before


@pytest.mark.asyncio
async def test_concurrent_writer_wins_without_a_force_update(project: World) -> None:
    writer = repository(project)
    original = await writer.read_original()
    paused = BeforeCreate()
    writer.launcher = paused

    async with asyncio.timeout(15):
        task = asyncio.create_task(writer.commit_verified(RUN, original, EDIT))
        try:
            home = await paused.ready
            git(project.home, "update-ref", REF, project.base, cwd=project.remote)
        finally:
            paused.release.set()
        with pytest.raises(LocalCandidateError, match="candidate_moved"):
            await task

    assert read(project, "rev-parse", REF) == f"{project.base}\n".encode()
    assert not home.exists()


@pytest.mark.asyncio
async def test_reject_changed_original_identity_content_and_unsafe_edits(
    project: World,
) -> None:
    writer = repository(project)
    original = await writer.read_original()
    before = refs(project)
    forged = (
        replace(original, content=b"forged"),
        replace(original, path="a.txt"),
        replace(original, repo="foreign"),
        replace(original, base_commit="1" * 40),
        replace(original, blob_sha="1" * 40),
    )

    for item in forged:
        with pytest.raises(LocalCandidateError, match="original_changed"):
            await writer.commit_verified(RUN, item, EDIT)
    for data in (original.content, b"\x00", b"\xff", b"x" * (MAX_FILE_BYTES + 1)):
        with pytest.raises(LocalCandidateError):
            await writer.commit_verified(RUN, original, data)
    with pytest.raises(LocalCandidateError, match="invalid_run_id"):
        await writer.commit_verified("../../main", original, EDIT)

    assert refs(project) == before


@pytest.mark.asyncio
async def test_reject_substituted_repository_and_symlinked_ref_parent(
    project: World,
) -> None:
    writer = repository(project)
    original = await writer.read_original()
    outside = project.root / "outside"
    outside.mkdir()
    parent = project.remote / "refs/heads/kora"
    parent.symlink_to(outside, target_is_directory=True)

    with pytest.raises(LocalCandidateError):
        await writer.commit_verified(RUN, original, EDIT)
    parent.unlink()
    previous = project.remote.rename(project.root / "moved.git")
    git(
        project.home,
        "clone",
        "--bare",
        "--no-local",
        str(previous),
        str(project.remote),
    )
    with pytest.raises(LocalCandidateError, match="repository_changed"):
        await writer.commit_verified(RUN, original, EDIT)
    with pytest.raises(LocalCandidateError, match="original_changed"):
        await repository(project).commit_verified(RUN, original, EDIT)

    assert not list(outside.iterdir())
    assert REF.encode() not in refs(project)


@pytest.mark.asyncio
async def test_refuse_nonregular_missing_binary_and_oversized_inputs(
    project: World,
) -> None:
    (project.seed / "link").symlink_to(TARGET)
    (project.seed / "large").write_bytes(b"x" * (MAX_FILE_BYTES + 1))
    (project.seed / "binary").write_bytes(b"abc\x00")
    git(project.home, "add", "-A", cwd=project.seed)
    git(project.home, "commit", "-qm", "test inputs", cwd=project.seed)
    git(project.home, "push", "-q", str(project.remote), "HEAD:main", cwd=project.seed)
    base = git(project.home, "rev-parse", "HEAD", cwd=project.seed)
    before = refs(project)

    for path in ("missing", "link", "large", "binary", "keep", "run.sh"):
        with pytest.raises(LocalCandidateError):
            await repository(project, base=base, path=path).read_original()
    with pytest.raises(LocalCandidateError):
        await repository(project, base="1" * 40).read_original()

    assert refs(project) == before


def test_only_canonical_bare_copies_and_literal_paths_are_accepted(
    project: World,
) -> None:
    alias = project.root / "alias"
    alias.symlink_to(project.remote, target_is_directory=True)
    state = refs(project)

    for path in (
        "../a.txt",
        "a//b",
        "/etc/file",
        ".git/config",
        "a/.kora/x",
        "-v",
        ":(glob)*",
        "x\\y",
        "a\n",
    ):
        with pytest.raises(LocalCandidateError, match="invalid_configuration"):
            repository(project, path=path)
    for revision in ("main", "0" * 40, project.base[:12], project.base + "^"):
        with pytest.raises(LocalCandidateError, match="invalid_configuration"):
            repository(project, base=revision)
    for directory in (alias, project.seed, project.seed / ".git"):
        with pytest.raises(LocalCandidateError):
            repository(replace(project, remote=directory))

    assert refs(project) == state


@pytest.mark.asyncio
async def test_pinned_sha256_base_survives_a_new_default_head(project: World) -> None:
    source = project.root / "sha256"
    copy = project.root / "sha256.git"
    git(project.home, "init", "--object-format=sha256", "-q", str(source))
    (source / "a.txt").write_bytes(b"first\n")
    git(project.home, "add", "a.txt", cwd=source)
    git(project.home, "commit", "-qm", "first", cwd=source)
    base = git(project.home, "rev-parse", "HEAD", cwd=source)
    (source / "a.txt").write_bytes(b"second\n")
    git(project.home, "commit", "-qam", "second", cwd=source)
    git(project.home, "clone", "--bare", "--no-local", str(source), str(copy))
    project = replace(project, remote=copy, base=base)
    writer = repository(project, path="a.txt")

    original = await writer.read_original()
    result = await writer.commit_verified("run_" + RUN, original, EDIT)
    with pytest.raises(LocalCandidateError, match="invalid_candidate"):
        await writer.read_verified(
            BRANCH, result.ref.commit, result.diff_sha256, result.replacement_sha256
        )

    assert original.content == b"first\n"
    assert result.ref.branch == BRANCH
    assert len(result.ref.commit) == 64
    assert read(project, "rev-parse", REF + "^") == f"{base}\n".encode()
    assert read(project, "show", "HEAD:a.txt") == b"second\n"
    assert read(project, "show", REF + ":a.txt") == EDIT


@pytest.mark.asyncio
async def test_an_oversized_diff_cannot_create_a_ref(project: World) -> None:
    (project.seed / TARGET).write_bytes(b"a" * MAX_FILE_BYTES)
    git(project.home, "commit", "-qam", "large", cwd=project.seed)
    git(project.home, "push", "-q", str(project.remote), "HEAD:main", cwd=project.seed)
    base = git(project.home, "rev-parse", "HEAD", cwd=project.seed)
    writer = repository(project, base=base)
    original = await writer.read_original()
    state = refs(project)
    recorded = RecordingLauncher()
    writer.launcher = recorded

    with pytest.raises(LocalCandidateError) as failed:
        await writer.commit_verified(RUN, original, b"b" * MAX_FILE_BYTES)

    assert failed.value.reason == "output_limit"
    assert any("--full-index" in spec.argv for spec in recorded.specs)
    assert not any("update-ref" in spec.argv for spec in recorded.specs)
    assert all(not spec.cwd.exists() for spec in recorded.specs)
    assert refs(project) == state


@pytest.mark.asyncio
async def test_rendered_diff_budget_is_checked_before_ref_creation(
    project: World,
) -> None:
    writer = repository(project)
    original = await writer.read_original()
    before = refs(project)
    edit = b"\t" * 512 + b"\n"
    rendered: list[str] = []

    def fits(diff: str) -> bool:
        rendered.append(diff)
        return len(json.dumps(diff).encode()) <= 1024

    with pytest.raises(LocalCandidateError, match="invalid_diff"):
        await writer.commit_verified(RUN, original, edit, allow_diff=fits)
    after_refusal = refs(project)
    saved = await writer.commit_verified(
        RUN, original, edit, allow_diff=lambda diff: diff == rendered[0]
    )

    assert after_refusal == before
    assert rendered == [saved.diff.decode()]
    assert len(saved.diff) <= 1024 < len(json.dumps(rendered[0]).encode())
    assert read(project, "rev-parse", REF) == f"{saved.ref.commit}\n".encode()


@pytest.mark.asyncio
async def test_concurrent_identical_creates_converge_on_one_commit(
    project: World,
) -> None:
    writer = repository(project)
    original = await writer.read_original()
    paused = BeforeCreate()
    writer.launcher = paused

    async with asyncio.timeout(15):
        task = asyncio.create_task(writer.commit_verified(RUN, original, EDIT))
        try:
            await paused.ready
            first = await repository(project).commit_verified(RUN, original, EDIT)
        finally:
            paused.release.set()
        second = await task

    assert first == second
    assert read(project, "rev-parse", REF) == f"{first.ref.commit}\n".encode()


@pytest.mark.asyncio
async def test_copy_cannot_start_borrowing_another_object_store(project: World) -> None:
    writer = repository(project)
    original = await writer.read_original()
    state = refs(project)
    alternate = project.remote / "objects/info/alternates"
    alternate.parent.mkdir(exist_ok=True)
    alternate.write_text(str(project.seed / ".git/objects") + "\n")

    with pytest.raises(LocalCandidateError, match="unsafe_repository"):
        await writer.commit_verified(RUN, original, EDIT)

    assert refs(project) == state


@pytest.mark.asyncio
async def test_read_verified_returns_exact_bytes_without_writing(
    project: World,
) -> None:
    writer = repository(project)
    edit = "заказ\r\nlast line".encode()
    saved = await writer.commit_verified(RUN, await writer.read_original(), edit)
    reader = repository(project)
    recorded = RecordingLauncher()
    reader.launcher = recorded
    before = refs(project)

    content = await reader.read_verified(
        BRANCH, saved.ref.commit, saved.diff_sha256, saved.replacement_sha256
    )

    assert content == edit
    assert refs(project) == before
    assert not any(
        {"update-ref", "commit-tree", "write-tree", "-w", "push"} & set(spec.argv)
        for spec in recorded.specs
    )
    assert all(not spec.cwd.exists() for spec in recorded.specs)


@pytest.mark.asyncio
async def test_read_verified_requires_canonical_pins_before_git(project: World) -> None:
    reader = repository(project)
    recorded = RecordingLauncher()
    reader.launcher = recorded
    digest = "a" * 64
    commit = "b" * 40
    invalid = (
        ("main", commit, digest, digest),
        ("kora/review/run_" + RUN, commit, digest, digest),
        (BRANCH.lower(), commit, digest, digest),
        ("kora/review/8" + RUN[1:], commit, digest, digest),
        (BRANCH + "\n", commit, digest, digest),
        (BRANCH, "0" * 40, digest, digest),
        (BRANCH, commit.upper(), digest, digest),
        (BRANCH, commit[:8], digest, digest),
        (BRANCH, commit + "^", digest, digest),
        (BRANCH, commit, digest.upper(), digest),
        (BRANCH, commit, digest, digest[:-1]),
    )

    for arguments in invalid:
        with pytest.raises(LocalCandidateError, match="invalid_candidate"):
            await reader.read_verified(*arguments)

    assert not recorded.specs


@pytest.mark.asyncio
async def test_read_verified_checks_both_digests_and_never_restores_a_deleted_ref(
    project: World,
) -> None:
    reader = repository(project)
    saved = await reader.commit_verified(RUN, await reader.read_original(), EDIT)
    commit = saved.ref.commit
    diff = saved.diff_sha256
    replacement = saved.replacement_sha256
    other = sha256(b"other").hexdigest()

    with pytest.raises(LocalCandidateError, match="candidate_changed"):
        await reader.read_verified(BRANCH, commit, other, replacement)
    with pytest.raises(LocalCandidateError, match="candidate_changed"):
        await reader.read_verified(BRANCH, commit, diff, other)
    with pytest.raises(LocalCandidateError, match="candidate_moved"):
        await reader.read_verified(BRANCH, project.base, diff, replacement)
    git(project.home, "update-ref", "-d", REF, cwd=project.remote)
    with pytest.raises(LocalCandidateError, match="candidate_moved"):
        await reader.read_verified(BRANCH, commit, diff, replacement)

    assert REF.encode() not in refs(project)


@pytest.mark.asyncio
async def test_read_verified_rehashes_the_pinned_commit(project: World) -> None:
    reader = repository(project)
    saved = await reader.commit_verified(RUN, await reader.read_original(), EDIT)
    commit = saved.ref.commit
    other = git(
        project.home,
        "commit-tree",
        commit + "^{tree}",
        "-p",
        project.base,
        "-m",
        "same tree and parent",
        cwd=project.remote,
    )
    objects = project.remote / "objects"
    (objects / other[:2] / other[2:]).replace(objects / commit[:2] / commit[2:])

    with pytest.raises(LocalCandidateError, match="invalid_object"):
        await reader.read_verified(
            BRANCH, commit, saved.diff_sha256, saved.replacement_sha256
        )

    assert read(project, "rev-parse", REF) == f"{commit}\n".encode()


@pytest.mark.parametrize("parents", ["missing", "different", "merge"])
@pytest.mark.asyncio
async def test_read_verified_requires_only_the_pinned_parent_even_for_identical_diff(
    project: World, parents: str
) -> None:
    reader = repository(project)
    saved = await reader.commit_verified(RUN, await reader.read_original(), EDIT)
    tree = saved.ref.commit + "^{tree}"
    args = {
        "missing": (),
        "different": ("-p", saved.ref.commit),
        "merge": ("-p", project.base, "-p", saved.ref.commit),
    }[parents]
    commit = git(
        project.home, "commit-tree", tree, *args, "-m", "other", cwd=project.remote
    )
    git(project.home, "update-ref", REF, commit, cwd=project.remote)

    with pytest.raises(LocalCandidateError, match="invalid_parent"):
        await reader.read_verified(
            BRANCH, commit, saved.diff_sha256, saved.replacement_sha256
        )

    assert read(project, "diff", "--full-index", project.base, commit) == saved.diff


@pytest.mark.parametrize("change", ["extra", "executable"])
@pytest.mark.asyncio
async def test_read_verified_checks_the_entire_change_even_with_matching_digests(
    project: World, change: str
) -> None:
    reader = repository(project)
    saved = await reader.commit_verified(RUN, await reader.read_original(), EDIT)
    git(project.home, "read-tree", saved.ref.commit, cwd=project.remote)
    path = TARGET if change == "executable" else "a.txt"
    blob = git(project.home, "rev-parse", f"{REF}:{path}", cwd=project.remote)
    git(
        project.home,
        "update-index",
        "--cacheinfo",
        "100755",
        blob,
        path,
        cwd=project.remote,
    )
    tree = git(project.home, "write-tree", cwd=project.remote)
    commit = git(
        project.home,
        "commit-tree",
        tree,
        "-p",
        project.base,
        "-m",
        "other",
        cwd=project.remote,
    )
    git(project.home, "update-ref", REF, commit, cwd=project.remote)
    diff = read(project, "diff", "--full-index", project.base, commit)

    with pytest.raises(LocalCandidateError):
        await reader.read_verified(
            BRANCH, commit, sha256(diff).hexdigest(), saved.replacement_sha256
        )

    assert read(project, "show", f"{commit}:{TARGET}") == EDIT
    assert diff != saved.diff


class MoveDuringDiff:
    def __init__(self, project: World) -> None:
        self.project = project

    async def run(self, spec: LaunchSpec) -> StepOutcome:
        outcome = await ProcessLauncher().run(spec)
        if "--full-index" in spec.argv:
            project = self.project
            git(project.home, "update-ref", REF, project.base, cwd=project.remote)
        return outcome


@pytest.mark.asyncio
async def test_read_verified_rechecks_live_branch_after_diff(project: World) -> None:
    reader = repository(project)
    saved = await reader.commit_verified(RUN, await reader.read_original(), EDIT)
    reader.launcher = MoveDuringDiff(project)

    with pytest.raises(LocalCandidateError, match="candidate_moved"):
        await reader.read_verified(
            BRANCH, saved.ref.commit, saved.diff_sha256, saved.replacement_sha256
        )

    assert read(project, "rev-parse", REF) == f"{project.base}\n".encode()
