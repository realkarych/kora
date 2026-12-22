import tempfile
from collections.abc import Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import replace
from pathlib import Path
from subprocess import TimeoutExpired
from typing import Final

from kora.executor.entry import Destinations, ReadsHeads
from kora.executor.launcher import (
    Ending,
    LaunchSpec,
    ProcessLauncher,
    StepLauncher,
)
from kora.executor.scan import InspectionSource, InspectionSources
from kora.ir import VcsRef
from kora.ir.json import JsonObject, parse_json_object
from kora.observability import CATALOG, EventSpec, FieldKind, Level
from kora.plugins.vcs.git.environment import git_environment, trusted_options
from kora.plugins.vcs.git.github import GitHubChangeRequests
from kora.plugins.vcs.git.github_model import GitHubConfiguration
from kora.plugins.vcs.git.plans import (
    CommitIdentity,
    PlanSettings,
    checkout_plan,
    is_branch,
    is_checkout_branch,
    is_checkout_ref,
    is_commit_message,
    is_object_id,
    is_publish_branch,
    publish_plan,
)
from kora.plugins.vcs.git.remotes import check_bare
from kora.plugins.vcs.git.source import GitInspectionSources
from kora.plugins.vcs.git.tools import GitTools, ToolRefused, resolve_git_tools
from kora.plugins.vcs.local import (
    DisplayText,
    LocalConfiguration,
    LocalEvents,
    LocalRepositories,
    LocalVcs,
    PinnedRemote,
    Remote,
    RemoteRefused,
    configuration_refused,
    local_events,
    located_remote,
    refusal,
    remote_path,
)
from kora.protocols.common import BoundaryModel, ProtocolContext
from kora.protocols.deadlines import NANOSECONDS_PER_SECOND
from kora.protocols.metadata import ProtocolName, ProviderMetadata
from kora.protocols.vcs import (
    ChangeRequestDispatch,
    ChangeRequestResult,
    ChangeRequestSearch,
    CheckoutPlan,
    CheckoutRequest,
    PublishPlan,
    PublishRequest,
    VcsCapabilities,
)

VERSION: Final[str] = "1"
PROVIDER_NAME: Final[str] = "git"
HEAD_TIMEOUT_NS: Final[int] = 30 * NANOSECONDS_PER_SECOND
HEAD_OUTPUT: Final[int] = 65_536
MISSING_REF_EXIT: Final[int] = 2
EVENTS: Final[LocalEvents] = local_events("vcs.git", PROVIDER_NAME)
CHANGE_REQUEST = CATALOG.register(
    EventSpec(
        "vcs.git.change_request",
        "vcs.git",
        Level.DEBUG,
        "a GitHub change request call finished",
        {"operation": FieldKind.STRING, "outcome": FieldKind.STRING},
    )
)


class IdentityConfiguration(BoundaryModel):
    name: DisplayText
    email: DisplayText


class GitConfiguration(LocalConfiguration):
    identity: IdentityConfiguration
    change_requests: GitHubConfiguration | None = None


CONFIG_SCHEMA: Final[JsonObject] = parse_json_object(
    GitConfiguration.model_json_schema()
)


class GitHeadReader(LocalRepositories[PinnedRemote], ReadsHeads):
    """Read branch heads from pinned local Git repositories."""

    def __init__(
        self, git: str, remotes: Mapping[str, PinnedRemote], launcher: StepLauncher
    ) -> None:
        super().__init__(PROVIDER_NAME, EVENTS, remotes)
        self.git = git
        self.launcher = launcher

    @classmethod
    def for_repositories(
        cls, paths: Mapping[str, str], search_path: Sequence[str]
    ) -> "GitHeadReader":
        remotes: dict[str, PinnedRemote] = {}
        try:
            with tempfile.TemporaryDirectory(prefix="kora-git-") as home:
                git = resolve_git_tools(search_path, Path(home)).git
                for repo, path in paths.items():
                    if not path.startswith("/") or remote_path(path) != path:
                        configuration_refused("remote_form_refused")
                    root = Path(path)
                    if (
                        (root / ".git").exists()
                        or (root / "commondir").exists()
                        or any(
                            (root / entry).is_symlink()
                            for entry in ("config", "HEAD", "objects", "refs")
                        )
                    ):
                        configuration_refused("remote_path_aliased")
                    remote = PinnedRemote(path)
                    check_bare(path, git, Path(home))
                    if remote.state() != "same":
                        configuration_refused("remote_changed")
                    remotes[repo] = remote
        except (RemoteRefused, ToolRefused) as refused:
            configuration_refused(refused.rule)
        except (OSError, TimeoutExpired):
            configuration_refused("git_unavailable")
        return cls(git, remotes, ProcessLauncher())

    async def head_sha(self, ref: VcsRef, ctx: ProtocolContext) -> str:
        remote = self.remote(ref.repo, ctx)
        if not is_branch(ref.branch):
            self.refuse(ctx, "vcs_request_invalid")
        name = f"refs/heads/{ref.branch}"
        try:
            with tempfile.TemporaryDirectory(prefix="kora-git-head-") as home:
                environment = git_environment(
                    self.git, home, trusted_options(f"{home}/hooks", ())
                )
                environment["GIT_CEILING_DIRECTORIES"] = str(Path(home).parent)
                outcome = await self.launcher.run(
                    LaunchSpec(
                        argv=(
                            self.git,
                            "ls-remote",
                            "--upload-pack=git upload-pack --strict",
                            "--exit-code",
                            "--refs",
                            "--end-of-options",
                            remote.path,
                            name,
                        ),
                        cwd=Path(home),
                        env=environment,
                        stdin=None,
                        timeout_ns=HEAD_TIMEOUT_NS,
                        stdout_limit=HEAD_OUTPUT,
                        stderr_limit=4096,
                    )
                )
        except OSError:
            self.refuse(ctx, "vcs_remote_unreachable")
        self.require_same(remote, ctx)
        if outcome.stdout_overflow:
            self.refuse(ctx, "vcs_remote_unreachable")
        if outcome.ending is Ending.EXITED and outcome.exit_code == MISSING_REF_EXIT:
            ctx.logger.emit(self.events.head_read, outcome="missing")
            raise refusal("vcs_ref_missing")
        if not outcome.succeeded:
            self.refuse(ctx, "vcs_remote_unreachable")
        return self.parsed_head(outcome.stdout, name, ctx)

    def parsed_head(self, output: bytes, name: str, ctx: ProtocolContext) -> str:
        expected = name.encode("utf-8")
        match = None
        if not output:
            self.refuse(ctx, "vcs_remote_unreachable")
        for line in output.splitlines():
            raw, _, ref = line.partition(b"\t")
            sha = raw.decode("ascii", "replace")
            if not is_object_id(sha) or not sha.strip("0"):
                self.refuse(ctx, "vcs_remote_unreachable")
            if ref == expected and match is None:
                match = sha
            elif not ref.endswith(b"/" + expected):
                self.refuse(ctx, "vcs_remote_unreachable")
        if match is None:
            ctx.logger.emit(self.events.head_read, outcome="missing")
            raise refusal("vcs_ref_missing")
        ctx.logger.emit(self.events.head_read, outcome="found")
        return match


class GitVcs(LocalVcs, Destinations, InspectionSources, ReadsHeads):
    name: str = PROVIDER_NAME
    config_schema: JsonObject = CONFIG_SCHEMA

    def __init__(
        self,
        configuration: GitConfiguration,
        launcher: StepLauncher | None = None,
    ) -> None:
        host = configuration.change_requests
        if host is not None and any(
            remote.binding == host.binding for remote in configuration.remotes.values()
        ):
            configuration_refused("github_and_local_binding_overlap")
        self.launcher = launcher or ProcessLauncher()
        identity = configuration.identity
        with tempfile.TemporaryDirectory(prefix="kora-git-") as home:
            try:
                self.git_tools: GitTools = resolve_git_tools(
                    configuration.tool_path, Path(home)
                )
            except ToolRefused as refused:
                configuration_refused(refused.rule)
            git = self.git_tools.git
            remotes = {
                repo: located_remote(
                    remote,
                    lambda path: check_bare(path, git, Path(home)),
                    (identity.name, identity.email),
                )
                for repo, remote in configuration.remotes.items()
            }
        super().__init__(PROVIDER_NAME, EVENTS, remotes)
        self._heads = GitHeadReader(git, remotes, self.launcher)
        self.identity = CommitIdentity(identity.name, identity.email)
        self.sources = GitInspectionSources(self.git_tools, self.launcher)
        self.github = (
            GitHubChangeRequests(host, host.tls()) if host is not None else None
        )

    def capabilities(self) -> VcsCapabilities:
        return replace(super().capabilities(), change_requests=self.github is not None)

    def configured_github(self, ctx: ProtocolContext) -> GitHubChangeRequests:
        if self.github is None:
            self.refuse(ctx, "vcs_request_invalid")
        return self.github

    async def lookup_change_request(
        self, request: ChangeRequestSearch, ctx: ProtocolContext
    ) -> ChangeRequestResult:
        result = await self.configured_github(ctx).lookup(request, ctx)
        ctx.logger.emit(CHANGE_REQUEST, operation="lookup", outcome=result.outcome)
        return result

    async def create_change_request(
        self, request: ChangeRequestDispatch, ctx: ProtocolContext
    ) -> ChangeRequestResult:
        result = await self.configured_github(ctx).create(request, ctx)
        ctx.logger.emit(CHANGE_REQUEST, operation="create", outcome=result.outcome)
        return result

    @property
    def tools(self) -> Mapping[str, str]:
        return self.git_tools.mapping()

    def settings(self, remote: Remote) -> PlanSettings:
        return PlanSettings(self.git_tools, remote.path, self.identity)

    async def checkout_plan(
        self, request: CheckoutRequest, ctx: ProtocolContext
    ) -> CheckoutPlan:
        remote = self.remote(request.repo, ctx)
        rev = request.rev
        if isinstance(rev, VcsRef):
            valid = is_object_id(rev.commit) and is_object_id(rev.base_commit)
        else:
            valid = is_object_id(rev) or is_checkout_ref(rev)
        if not valid or not is_checkout_branch(request.branch):
            self.refuse(ctx, "vcs_request_invalid")
        plan = checkout_plan(self.settings(remote), rev, request.branch)
        ctx.logger.emit(self.events.planned, kind="checkout")
        return plan

    async def publish_plan(
        self, request: PublishRequest, ctx: ProtocolContext
    ) -> PublishPlan:
        remote = self.remote(request.repo, ctx)
        if not is_publish_branch(request.branch) or not is_commit_message(
            request.commit_message
        ):
            self.refuse(ctx, "vcs_request_invalid")
        plan = publish_plan(
            self.settings(remote),
            request.repo,
            request.branch,
            request.commit_message,
            ctx.clock.now(),
        )
        ctx.logger.emit(self.events.planned, kind="publish")
        return plan

    def open(
        self, prepared_location: str
    ) -> AbstractAsyncContextManager[InspectionSource]:
        return self.sources.open(prepared_location)

    async def head_sha(self, ref: VcsRef, ctx: ProtocolContext) -> str:
        return await self._heads.head_sha(ref, ctx)


def create_provider(configuration: JsonObject) -> GitVcs:
    return GitVcs(GitConfiguration.model_validate(configuration))


def provider_metadata() -> ProviderMetadata:
    return ProviderMetadata(
        ProtocolName.VCS, PROVIDER_NAME, create_provider, CONFIG_SCHEMA, VERSION
    )
