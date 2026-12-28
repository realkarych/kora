import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest

from kora.ir.agent_workspace import RepositoryRequest
from kora.plugins.harness.coding_media import MAX_IMAGE_BYTES
from kora.plugins.vcs.git.personal import MAX_PATCH_BYTES, WorktreeError
from kora.standalone.personal_repositories import (
    SKILL_BYTES,
    PersonalRepositories,
    RepositoryConfigurationError,
)
from tests.plugins.vcs.git_support import git

ATTEMPT = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
SCREEN = Path(__file__).resolve().parents[3] / "docs/public/screens/launch-light.png"
SKILL = ".agents/skills/check/SKILL.md"


def checkout(home: Path) -> tuple[PersonalRepositories, RepositoryRequest]:
    source = home / "demo"
    git(home, "init", str(source))
    skill = source / SKILL
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: check\ndescription: Check the app.\n---\nRun tests.\n")
    (source / "screen.png").write_bytes(SCREEN.read_bytes())
    (source / "broken.png").write_bytes(b"not a png")
    (source / "alias.png").symlink_to("screen.png")
    (source / "data").write_text("original\n")
    (source / ".gitignore").write_text("ignored\n")
    git(home, "add", ".", cwd=source)
    git(home, "commit", "-m", "initial", cwd=source)
    revision = git(home, "rev-parse", "HEAD", cwd=source)
    (source / "data").write_text("personal change\n")
    (source / "private").write_text("left in the source checkout")
    profile = PersonalRepositories.configured(
        json.dumps({"site": {"path": str(source), "rev": revision}}),
        "/usr/bin:.:/bin",
        home,
    )
    return profile, RepositoryRequest(
        "site", revision, False, ("screen.png",), (SKILL,)
    )


@pytest.mark.asyncio
async def test_coding_patch_applies_without_changing_the_source_or_agent_index(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    profile, request = checkout(home)
    deadline = asyncio.get_running_loop().time() + 30
    stop = asyncio.Event()
    source = home / "demo"
    before = git(home, "status", "--porcelain", cwd=source)
    repo, workspace = await profile.prepare(
        request, ATTEMPT, stop=stop, deadline=deadline
    )
    root = workspace.root
    initial = (root / "data").read_text()
    (root / "staged").write_text("before staging\n")
    git(home, "add", "staged", cwd=root)
    (root / "staged").write_text("after staging\n")
    (root / "ignored").write_text("ignored\n")
    (root / "data").unlink()
    (root / "new").write_bytes(b"new\x00data")

    await repo.save_patch(root, deadline=deadline, stop=stop)
    patch = root.with_suffix(".patch")
    clean = home / "clean"
    git(home, "clone", "--local", str(source), str(clean))
    git(home, "apply", str(patch), cwd=clean)

    assert (
        root == home / ".local/share/kora/personal/worktrees/demo" / f"kora-{ATTEMPT}"
    )
    assert git(home, "branch", "--show-current", cwd=root) == f"kora/{ATTEMPT}"
    assert initial == "original\n"
    assert workspace.search_path == "/usr/bin:/bin"
    assert workspace.images == (root / "screen.png",)
    assert workspace.skills == (root / SKILL,)
    assert not workspace.mcp
    assert not (root / "private").exists()
    assert git(home, "status", "--porcelain", cwd=source) == before
    assert (source / "data").read_text() == "personal change\n"
    assert git(home, "show", ":staged", cwd=root) == "before staging"
    assert (clean / "staged").read_text() == "after staging\n"
    assert (clean / "new").read_bytes() == b"new\x00data"
    assert not (clean / "data").exists()
    assert not (clean / "ignored").exists()
    assert patch.stat().st_mode & 0o777 == 0o600


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["switch", "missing", "replace", "cancel"])
async def test_collects_only_the_assigned_branch_of_the_registered_repository(
    tmp_path: Path, change: str
) -> None:
    home = tmp_path.resolve()
    profile, request = checkout(home)
    stop = asyncio.Event()
    deadline = asyncio.get_running_loop().time() + 30
    repo, workspace = await profile.prepare(
        request, ATTEMPT, stop=stop, deadline=deadline
    )
    root = workspace.root
    if change == "switch":
        git(home, "checkout", "-b", "other", cwd=root)
    elif change == "missing":
        (root / ".git").unlink()
    elif change == "replace":
        other = home / "other"
        git(home, "clone", "--local", str(repo.source), str(other))
        root.rename(root.with_suffix(".old"))
        git(home, "worktree", "add", "-b", f"kora/{ATTEMPT}", str(root), cwd=other)
    elif change == "cancel":
        asyncio.get_running_loop().call_soon(stop.set)

    with pytest.raises(WorktreeError):
        await repo.save_patch(root, deadline=deadline, stop=stop)

    assert not root.with_suffix(".patch").exists()
    assert (repo.source / "data").read_text() == "personal change\n"


@pytest.mark.asyncio
async def test_existing_patch_cannot_be_overwritten_and_deletions_are_preserved(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    profile, request = checkout(home)
    stop = asyncio.Event()
    deadline = asyncio.get_running_loop().time() + 30
    repo, workspace = await profile.prepare(
        request, ATTEMPT, stop=stop, deadline=deadline
    )
    root = workspace.root
    git(home, "rm", "-r", ".", cwd=root)

    await repo.save_patch(root, deadline=deadline, stop=stop)
    (root / "new").write_text("second save")
    with pytest.raises(FileExistsError):
        await repo.save_patch(root, deadline=deadline, stop=stop)

    patch = root.with_suffix(".patch").read_bytes()
    assert b"deleted file mode" in patch
    assert b"second save" not in patch


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["stopped", "expired", "mcp", "rev", "missing", "alias", "broken"]
)
async def test_coding_preflight_failure_leaves_original_work_untouched(
    tmp_path: Path, case: str
) -> None:
    home = tmp_path.resolve()
    profile, request = checkout(home)
    stop = asyncio.Event()
    deadline = asyncio.get_running_loop().time() + 30
    if case == "stopped":
        stop.set()
    elif case == "expired":
        deadline = 0
    elif case == "mcp":
        request = replace(request, mcp=True)
    elif case == "rev":
        request = replace(request, rev="0" * 40)
    else:
        request = replace(request, images=(case + ".png",))

    with pytest.raises(WorktreeError):
        await profile.prepare(request, ATTEMPT, stop=stop, deadline=deadline)

    assert not profile.repositories[0].parent.exists()
    assert (home / "demo" / "data").read_text() == "personal change\n"


@pytest.mark.parametrize(
    "value",
    [
        "",
        "{}",
        '{"demo": {}, "demo": {}}',
        '{"demo": {"path": ".", "rev": "main"}}',
        '{"demo": {"path": "/private", "rev": "main", "mcp": 1}}',
        '{"demo": {"path": "/tmp", "rev": "main", "token": "secret"}}',
    ],
)
def test_invalid_registration_cannot_turn_on_coding(tmp_path: Path, value: str) -> None:
    path = "/bin:/usr/bin"

    with pytest.raises(RepositoryConfigurationError) as caught:
        PersonalRepositories.configured(value, path, tmp_path)

    assert str(caught.value) == ""
    assert PersonalRepositories.configured(None, path, tmp_path).projects == ()


def test_missing_checkout_in_registration_has_a_bounded_error(tmp_path: Path) -> None:
    value = json.dumps(
        {"project": {"path": str(tmp_path / "missing"), "rev": "a" * 40}}
    )

    with pytest.raises(RepositoryConfigurationError) as caught:
        PersonalRepositories.configured(value, "/bin", tmp_path)

    assert str(caught.value) == ""


@pytest.mark.parametrize("invalid", ["symlink", "file", "cycle", "overlap"])
def test_registration_refuses_unusable_worktree_directories(
    tmp_path: Path, invalid: str
) -> None:
    home = tmp_path.resolve()
    _, request = checkout(home)
    source, parent = home / "demo", home / ".local"
    if invalid == "overlap":
        target = parent / "share/kora/personal/worktrees" / source.name
        target.parent.mkdir(parents=True)
        source = source.rename(target)
    elif invalid == "file":
        parent.touch()
    elif invalid == "cycle":
        parent.symlink_to(parent)
    else:
        real = home / "external"
        real.mkdir()
        parent.symlink_to(real)
    value = json.dumps({"site": {"path": str(source), "rev": request.rev}})

    with pytest.raises(RepositoryConfigurationError) as caught:
        PersonalRepositories.configured(value, "/bin", home)

    assert str(caught.value) == ""
    assert (source / "data").read_text() == "personal change\n"


@pytest.mark.asyncio
async def test_checkout_rechecks_the_parent_after_registration(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    profile, request = checkout(home)
    destination = home / "external"
    destination.mkdir()
    (home / ".local").symlink_to(destination)
    deadline = asyncio.get_running_loop().time() + 30

    with pytest.raises(WorktreeError):
        await profile.prepare(request, ATTEMPT, stop=asyncio.Event(), deadline=deadline)

    assert not list(destination.iterdir())
    assert (home / "demo" / "data").read_text() == "personal change\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["images", "skills", "nul", "empty", "encoding"])
async def test_shared_input_budgets_and_skill_text_are_checked_before_checkout(
    tmp_path: Path, case: str
) -> None:
    home = tmp_path.resolve()
    _, request = checkout(home)
    source = home / "demo"
    if case == "images":
        image = SCREEN.read_bytes()
        padding = bytes(MAX_IMAGE_BYTES - len(image))
        name = "full.png"
        (source / name).write_bytes(image[:-12] + padding + image[-12:])
        request = replace(request, images=(name, "screen.png"))
    else:
        name = "extra/SKILL.md"
        (source / name).parent.mkdir()
        (source / name).write_bytes(
            {
                "skills": b"x" * SKILL_BYTES,
                "nul": b"bad\0text",
                "empty": b" \n\t",
                "encoding": b"\xff",
            }[case]
        )
        request = replace(request, skills=(name, SKILL))
    git(home, "add", name, cwd=source)
    git(home, "commit", "-m", "extra inputs", cwd=source)
    revision = git(home, "rev-parse", "HEAD", cwd=source)
    profile = PersonalRepositories.configured(
        json.dumps({"site": {"path": str(source), "rev": revision}}), "/bin", home
    )
    request = replace(request, rev=revision)
    deadline = asyncio.get_running_loop().time() + 30

    with pytest.raises(WorktreeError):
        await profile.prepare(request, ATTEMPT, stop=asyncio.Event(), deadline=deadline)

    assert not profile.repositories[0].parent.exists()
    assert (source / "data").read_text() == "personal change\n"


@pytest.mark.asyncio
async def test_oversized_patch_preserves_edits_without_saving_a_partial_diff(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    profile, request = checkout(home)
    stop = asyncio.Event()
    deadline = asyncio.get_running_loop().time() + 30
    repo, workspace = await profile.prepare(
        request, ATTEMPT, stop=stop, deadline=deadline
    )
    generated = workspace.root / "generated"
    generated.write_bytes(b"x" * MAX_PATCH_BYTES)

    with pytest.raises(WorktreeError):
        await repo.save_patch(workspace.root, deadline=deadline, stop=stop)

    assert generated.stat().st_size == MAX_PATCH_BYTES
    assert not workspace.root.with_suffix(".patch").exists()
    assert not (home / "demo" / "generated").exists()


@pytest.mark.parametrize("separator", ["", ":", ","])
def test_personal_paths_pin_head_without_granting_team_or_mcp(
    tmp_path: Path, separator: str
) -> None:
    home = tmp_path.resolve()
    _, request = checkout(home)
    paths = [str(home / "demo")]
    if separator:
        other = home / "second"
        other.mkdir()
        checkout(other)
        (other / "demo").rename(other / "app")
        paths.append("~/second/app")
    value = separator.join(paths)

    configured = PersonalRepositories.configured(value, "/bin", home)
    with pytest.raises(RepositoryConfigurationError):
        PersonalRepositories.configured(value, "/bin", home, team=True)
    with pytest.raises(RepositoryConfigurationError):
        PersonalRepositories.configured(f"{paths[0]}:{paths[0]}", "/bin", home)

    assert [item.repo for item in configured.projects] == (
        ["demo", "app"] if separator else ["demo"]
    )
    assert configured.projects[0].rev == request.rev
    assert all(not item.mcp for item in configured.projects)
    assert (
        configured.repositories[0].parent
        == home / ".local/share/kora/personal/worktrees/demo"
    )


def test_both_personal_registrations_honor_private_worktree_root_only(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    _, request = checkout(home)
    path = str(home / "demo")
    mapping = json.dumps({"alias": {"path": path, "rev": request.rev}})
    root = home / "custom"
    root.mkdir(mode=0o700)
    unsafe = home / "shared"
    unsafe.mkdir()
    unsafe.chmod(0o777)

    simple = PersonalRepositories.configured(path, "/bin", home, worktrees=root)
    mapped = PersonalRepositories.configured(mapping, "/bin", home, worktrees=root)
    team = PersonalRepositories.configured(
        mapping, "/bin", home, team=True, worktrees=root
    )
    with pytest.raises(RepositoryConfigurationError):
        PersonalRepositories.configured(mapping, "/bin", home, worktrees=unsafe)
    with pytest.raises(RepositoryConfigurationError):
        PersonalRepositories.configured(path, "/bin", home, worktrees=home / "demo")

    assert (
        simple.repositories[0].parent == mapped.repositories[0].parent == root / "demo"
    )
    assert team.repositories[0].parent == home / "src/worktrees/demo"
    assert not list(root.iterdir())
