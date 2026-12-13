from collections.abc import Callable
from dataclasses import dataclass
from subprocess import TimeoutExpired
from typing import NoReturn

from kora.executor.launcher import run_sync
from kora.executor.steps import ToolMissing, resolve_tools
from kora.ir.json import JsonShapeError, parse_json_object
from kora.ir.vcs_ref_json import canonical_bytes
from kora.plugins.runtime.local.bound_checkout import BoundCheckout
from kora.plugins.runtime.local.spawn import SYSTEM_PATH
from kora.plugins.vcs.git import GitConfiguration, GitVcs
from kora.plugins.vcs.git.environment import git_environment, trusted_options
from kora.protocols.errors import KoraProtocolError
from kora.protocols.time import Clock
from kora.testing.seed_checkout import (
    DECOY_SCRIPT,
    FIXTURE_TIMEOUT_NS,
    SEED_TEXT,
    SeedCheckout,
)


@dataclass(frozen=True, slots=True, repr=False)
class ConfiguredSeed:
    configuration: GitConfiguration
    original: bytes
    provider: GitVcs
    checkout: SeedCheckout

    def current(self) -> bool:
        configuration = self.configuration
        provider = self.provider
        remote = provider.remotes.get("local")
        return (
            remote is not None
            and len(provider.remotes) == len(configuration.remotes) == 1
            and configuration.remotes.get("local") is remote.configuration
            and configuration.tool_path == tuple(SYSTEM_PATH.split(":"))
            and configuration.identity.name == provider.identity.name
            and configuration.identity.email == provider.identity.email
            and configuration.change_requests is None
            and provider.github is None
            and provider.name == "git"
        )


def create_seed_repository(
    original_root: BoundCheckout,
    original_remote: BoundCheckout,
    clock: Clock,
    *,
    before_git: Callable[[str], int] | None = None,
) -> tuple[GitVcs, SeedCheckout]:
    seed = configured_seed_repository(
        original_root, original_remote, clock, before_git=before_git
    )
    return seed.provider, seed.checkout


def configured_seed_repository(
    original_root: BoundCheckout,
    original_remote: BoundCheckout,
    clock: Clock,
    *,
    before_git: Callable[[str], int] | None = None,
) -> ConfiguredSeed:
    try:
        return _build_seed(original_root, original_remote, clock, before_git)
    except (OSError, TimeoutExpired, ToolMissing, UnicodeError, JsonShapeError):
        _refuse()


def _refuse() -> NoReturn:
    raise KoraProtocolError(
        "testing_repository_failed", "repository preparation failed", False, {}
    ) from None


def _build_seed(
    original_root: BoundCheckout,
    original_remote: BoundCheckout,
    clock: Clock,
    before_git: Callable[[str], int] | None,
) -> ConfiguredSeed:
    root = original_root.path
    remote = original_remote.path
    home = root / "home"
    home.mkdir(mode=0o700)
    hooks = root / "hooks"
    hooks.mkdir(mode=0o700)
    seed = root / "seed"
    seed.mkdir(mode=0o700)
    git = resolve_tools(("git",), SYSTEM_PATH.split(":"))["git"]
    environment = git_environment(git, str(home), trusted_options(str(hooks), ()))
    environment.update(
        {
            "GIT_AUTHOR_NAME": "kora",
            "GIT_AUTHOR_EMAIL": "kora@example.invalid",
            "GIT_COMMITTER_NAME": "kora",
            "GIT_COMMITTER_EMAIL": "kora@example.invalid",
        }
    )

    def command(*arguments: str) -> str:
        timeout = FIXTURE_TIMEOUT_NS
        if before_git is not None:
            timeout = min(timeout, before_git(git))
        result = run_sync((git, *arguments), seed, environment, timeout)
        if result.exit_code != 0:
            _refuse()
        return result.stdout.decode("utf-8").strip()

    command("init", "--bare", "--template=", str(remote))
    if before_git is not None:
        before_git(git)
    configuration = GitConfiguration.model_validate(
        {
            "tool_path": SYSTEM_PATH.split(":"),
            "identity": {"name": "kora", "email": "kora@example.invalid"},
            "remotes": {
                "local": {
                    "path": str(remote),
                    "binding": "testing-local",
                    "binding_revision": 1,
                    "credential_mode": "local_credential_free",
                    "principal": {
                        "provider_instance": "testing",
                        "stable_id": "testing",
                        "display_name": "testing",
                    },
                }
            },
        }
    )
    original = canonical_bytes(parse_json_object(configuration.model_dump(mode="json")))
    provider = GitVcs(configuration)
    if before_git is None:
        command("init", "--template=", str(seed))
    else:
        before_git(git)
    (seed / "seed.txt").write_bytes(SEED_TEXT)
    (seed / "script.json").write_bytes(DECOY_SCRIPT)
    if before_git is None:
        command("add", "seed.txt", "script.json")
        command("commit", "-m", "Seed testing repository")
        command("push", str(remote), "HEAD:refs/heads/kora")
        ref = "HEAD"
        expected = None
    else:
        environment["GIT_DIR"] = str(remote)
        environment["GIT_WORK_TREE"] = str(seed)
        environment["GIT_INDEX_FILE"] = str(seed / "index")
        blobs = command(
            "hash-object", "-w", "--no-filters", "--", "seed.txt", "script.json"
        ).splitlines()
        if len(blobs) != 2:
            _refuse()
        text, script = blobs
        command(
            "update-index",
            "--add",
            "--cacheinfo",
            f"100644,{text},seed.txt",
            "--cacheinfo",
            f"100644,{script},script.json",
        )
        tree = command("write-tree")
        commit = command("commit-tree", tree, "-m", "Seed testing repository")
        ref = "refs/heads/kora"
        command("update-ref", "--no-deref", ref, commit, "")
        expected = (commit, tree, text, script)
    object_format = command("rev-parse", "--show-object-format")
    objects = tuple(
        command(
            "rev-parse",
            ref,
            f"{ref}^{{tree}}",
            f"{ref}:seed.txt",
            f"{ref}:script.json",
        ).splitlines()
    )
    if expected is not None and objects != expected:
        _refuse()
    seed_checkout = SeedCheckout(
        original_root,
        original_remote,
        git,
        object_format,
        objects,
        clock,
    )
    return ConfiguredSeed(configuration, original, provider, seed_checkout)
