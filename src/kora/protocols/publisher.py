from dataclasses import dataclass
from hashlib import sha256
from typing import Annotated, Literal, Protocol, Self, TypeVar, cast, runtime_checkable

from pydantic import Field, StrictBool, StrictInt, StrictStr, model_validator

from kora.ir.vcs_ref_json import canonical_bytes
from kora.protocols.boundary import BoundaryModel
from kora.protocols.draft_action import PullNumber, PullUrl, RepositoryId
from kora.protocols.identity import Sha256
from kora.protocols.inbox import CommitSha, Key, Step
from kora.protocols.metadata import ProtocolName, ProviderMetadata

Provider = Literal["github", "gitlab", "confluence", "telegram"]
Name = Annotated[StrictStr, Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")]
LogicalName = Annotated[
    StrictStr, Field(pattern=r"^[a-z][a-z0-9_]{0,62}:[a-z][a-z0-9_]{0,62}$")
]


class PublisherRefused(ValueError):
    def __init__(self) -> None:
        super().__init__("Publication is unavailable for this target.")


class Target(BoundaryModel):
    name: LogicalName
    require_approval: StrictBool = True
    informational_no_approval: StrictBool = False

    @model_validator(mode="after")
    def approval_policy(self) -> Self:
        if self.require_approval == self.informational_no_approval or (
            self.informational_no_approval and not isinstance(self, TelegramTarget)
        ):
            raise PublisherRefused()
        return self


class RepositoryTarget(Target):
    kind: Literal["github", "gitlab"]
    repo: Annotated[
        StrictStr,
        Field(pattern=r"^[a-zA-Z0-9_-]{1,100}/[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,99}$"),
    ]
    repository_id: RepositoryId
    account_id: RepositoryId
    base_branch: Annotated[
        StrictStr, Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,99}$")
    ]
    draft_only: StrictBool = True

    @model_validator(mode="after")
    def only_drafts(self) -> Self:
        if not self.draft_only:
            raise PublisherRefused()
        return self


class ConfluenceTarget(Target):
    kind: Literal["confluence"] = "confluence"
    site: Annotated[StrictStr, Field(pattern=r"^[a-z][a-z0-9-]{0,61}[a-z0-9]$")]
    space: Annotated[StrictStr, Field(pattern=r"^[A-Z][A-Z0-9]{0,31}$")]
    parent_page: RepositoryId


class TelegramTarget(Target):
    kind: Literal["telegram"] = "telegram"
    chat_id: Annotated[StrictStr, Field(pattern=r"^-?[1-9][0-9]{0,15}$")]
    max_bytes: Annotated[StrictInt, Field(ge=1, le=4096)]


Destination = Annotated[
    RepositoryTarget | ConfluenceTarget | TelegramTarget, Field(discriminator="kind")
]


class Grant(BoundaryModel):
    namespace_id: Key
    graph_id: Key
    graph_version_id: Key
    step: Step
    destination: LogicalName


class PublicationIntent(BoundaryModel):
    grant: Grant
    target: Destination
    run_id: Key
    node_id: Key
    approval_id: Key | None
    approval_revision: Sha256 | None
    artifact_id: Key
    artifact_digest: Sha256
    checks: Annotated[dict[Name, Sha256], Field(min_length=1, max_length=24)]
    commit: CommitSha | None = None
    base_commit: CommitSha | None = None

    @model_validator(mode="after")
    def binding(self) -> Self:
        vcs = isinstance(self.target, RepositoryTarget)
        if (
            self.target.name != self.grant.destination
            or self.target.require_approval != (self.approval_id is not None)
            or self.target.require_approval != (self.approval_revision is not None)
            or vcs != (self.commit is not None)
            or vcs != (self.base_commit is not None)
            or vcs
            and self.commit == self.base_commit
        ):
            raise PublisherRefused()
        return self

    @property
    def branch(self) -> str:
        return f"kora/review/{self.run_id}"

    def digest(self) -> str:
        return sha256(canonical_bytes(self.model_dump(mode="json"))).hexdigest()


def external_link(target: Destination, number: int) -> str | None:
    if isinstance(target, RepositoryTarget):
        if target.kind == "github":
            return f"https://github.com/{target.repo}/pull/{number}"
        return f"https://gitlab.com/{target.repo}/-/merge_requests/{number}"
    if isinstance(target, ConfluenceTarget):
        return (
            f"https://{target.site}.atlassian.net/wiki/spaces/{target.space}"
            f"/pages/{number}"
        )
    return None


class PublisherReply(BoundaryModel):
    model_config = {"revalidate_instances": "always"}

    intent_digest: Sha256
    status: Literal["published", "created", "observed", "refused", "unknown"]
    number: PullNumber | None = None
    url: PullUrl | None = None
    head_sha: CommitSha | None = None
    account_id: RepositoryId | None = None

    def verify(self, intent: PublicationIntent, expected: str) -> None:
        target = intent.target
        if self.intent_digest != intent.digest():
            raise PublisherRefused()
        if self.status in ("unknown", "refused"):
            if any(
                v is not None
                for v in (self.number, self.url, self.head_sha, self.account_id)
            ):
                raise PublisherRefused()
            return
        if (
            self.status != expected
            or self.head_sha != intent.commit
            or self.account_id
            != (target.account_id if isinstance(target, RepositoryTarget) else None)
            or (self.status == "published") != (self.number is None)
            or self.url
            != (None if self.number is None else external_link(target, self.number))
        ):
            raise PublisherRefused()


Reply = TypeVar("Reply", covariant=True)


@runtime_checkable
class VcsPublisher(Protocol[Reply]):
    async def publish_ref(self) -> Reply: ...
    async def create_request(self) -> Reply: ...
    async def lookup_readonly(self) -> Reply: ...


@runtime_checkable
class ServicePublisher(Protocol[Reply]):
    async def publish_once(self) -> Reply: ...
    async def lookup_readonly(self) -> Reply: ...


Publisher = VcsPublisher[PublisherReply] | ServicePublisher[PublisherReply]


@dataclass(frozen=True, slots=True, repr=False)
class Binding:
    target: Destination
    provider: ProviderMetadata

    def prepare(self, intent: PublicationIntent, payload: bytes) -> Publisher:
        adapter = self.provider.implementation(intent, payload)
        if isinstance(adapter, VcsPublisher | ServicePublisher):
            return cast(Publisher, adapter)
        raise PublisherRefused()


@dataclass(frozen=True, slots=True, repr=False)
class PublisherCatalog:
    bindings: tuple[Binding, ...]
    grants: tuple[Grant, ...]

    def preflight(self, grant: Grant) -> Binding:
        matches = [b for b in self.bindings if b.target.name == grant.destination]
        if grant not in self.grants or len(matches) != 1:
            raise PublisherRefused()
        binding = matches[0]
        metadata = binding.provider
        if (
            metadata.protocol != ProtocolName.PUBLISHER
            or metadata.name != grant.destination.split(":")[0]
            or metadata.config_schema.get("additionalProperties") is not False
        ):
            raise PublisherRefused()
        return binding
