import asyncio
import secrets
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Annotated, ClassVar, Literal, Self

from pydantic import ConfigDict, Field, StrictInt, field_validator, model_validator

from kora.engine.repair_plan import (
    DraftIntent,
    DraftOperation,
    DraftPublisher,
    DraftReply,
)
from kora.ir.vcs_ref_json import canonical_bytes, decode_strict_json
from kora.models.run_events import ULID_PATTERN
from kora.observability.errors import clear_exception_details, raise_safe
from kora.plugins.vcs.git.github_model import LOGIN, OBJECT_NAME
from kora.plugins.vcs.git.plans import is_checkout_branch
from kora.protocols.boundary import BoundaryModel
from kora.protocols.draft_action import PullNumber
from kora.protocols.identity import Sha256
from kora.protocols.inbox import BoundApprovalItem
from kora.protocols.vcs import BranchText, RelativePath, RepoText
from kora.standalone.repair_transport import RepairTransport

Operation = Literal["publish", "create", "lookup"]
Status = Literal["published", "created", "observed", "refused", "unknown"]
PositiveId = Annotated[StrictInt, Field(gt=0, le=9223372036854775807)]
Commit = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
_SUCCESS: dict[Operation, Status] = {
    "publish": "published",
    "create": "created",
    "lookup": "observed",
}


class PublisherRefused(ValueError):
    pass


class _Record(BoundaryModel):
    model_config = ConfigDict(strict=True, revalidate_instances="always")


class Target(_Record):
    mode: Literal["simulation", "github"]
    owner: str
    repository: str
    repository_id: PositiveId
    base_branch: BranchText
    app_id: PositiveId
    installation_id: PositiveId
    bot_account_id: PositiveId

    @model_validator(mode="after")
    def valid_destination(self) -> Self:
        if (
            not LOGIN.fullmatch(self.owner)
            or "[" in self.owner
            or not OBJECT_NAME.fullmatch(self.repository)
            or self.repository in (".", "..")
            or not is_checkout_branch(self.base_branch)
        ):
            raise ValueError("invalid publisher destination")
        return self


class Source(_Record):
    repo: RepoText
    branch: Annotated[str, Field(pattern=f"^kora/review/{ULID_PATTERN}$")]
    base_commit: Commit
    commit: Commit
    path: RelativePath
    diff_sha256: Sha256
    replacement_sha256: Sha256
    approval_id: Annotated[str, Field(pattern=f"^{ULID_PATTERN}$")]
    revision: Sha256

    @field_validator("path")
    @classmethod
    def valid_path(cls, value: str) -> str:
        if not value.isprintable() or ".git" in value.casefold().split("/"):
            raise ValueError("invalid repair path")
        return value


def intent_digest(target: Target, source: Source) -> str:
    document = canonical_bytes(
        {
            "target": target.model_dump(mode="json"),
            "source": source.model_dump(mode="json"),
        }
    )
    return sha256(document).hexdigest()


class _Envelope(_Record):
    version: Annotated[StrictInt, Field(ge=1, le=1)]
    nonce: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    intent_sha256: Sha256


class Request(_Envelope):
    operation: Operation
    target: Target
    source: Source

    @model_validator(mode="after")
    def bound_intent(self) -> Self:
        if self.intent_sha256 != intent_digest(self.target, self.source):
            raise ValueError("publisher intent mismatch")
        return self


class Reply(_Envelope):
    status: Status
    number: PullNumber | None
    account_id: PositiveId | None

    @model_validator(mode="after")
    def valid_evidence(self) -> Self:
        if (self.number is not None) != (self.status in ("created", "observed")):
            raise ValueError("invalid pull request evidence")
        if (self.account_id is not None) != (self.status in _SUCCESS.values()):
            raise ValueError("invalid publisher identity")
        return self

    def matches(self, request: Request) -> bool:
        if self.nonce != request.nonce or self.intent_sha256 != request.intent_sha256:
            return False
        if self.status in ("refused", "unknown"):
            return True
        return (
            self.status == _SUCCESS[request.operation]
            and self.account_id == request.target.bot_account_id
        )


@dataclass(frozen=True, slots=True, repr=False, init=False)
class Publisher:
    path: Path
    target: Target
    _transport: RepairTransport
    _timeout_seconds: ClassVar[float] = 30.0

    def __init__(self, path: Path, target: Target) -> None:
        try:
            object.__setattr__(self, "target", Target.model_validate(target))
            object.__setattr__(self, "_transport", RepairTransport(path))
            object.__setattr__(self, "path", path)
        except (OSError, ValueError):
            del self, path, target
            raise_safe(PublisherRefused())

    async def _call(self, operation: Operation, source: Source) -> Reply:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout_seconds
        source = Source.model_validate(source)
        request = Request(
            version=1,
            nonce=secrets.token_hex(16),
            operation=operation,
            intent_sha256=intent_digest(self.target, source),
            target=self.target,
            source=source,
        )
        response = await self._transport.exchange(
            request.model_dump(mode="json"), deadline
        )
        reply = Reply.model_validate(response)
        if not reply.matches(request) or loop.time() >= deadline:
            raise PublisherRefused
        return reply

    async def call(self, operation: Operation, source: Source) -> Reply:
        """Issue one request. After an ambiguous write, use only lookup."""
        try:
            return await self._call(operation, source)
        except asyncio.CancelledError as cancelled:
            clear_exception_details(cancelled)
            del self, operation, source
            raise
        except (OSError, ValueError):
            del self, operation, source
            raise_safe(PublisherRefused())


def configured_publisher(raw: str, checker: Path) -> DraftPublisher:
    config = decode_strict_json(raw.encode(), 16384, 2)
    if (
        not isinstance(config, dict)
        or config.keys() != {"socket", "target"}
        or not isinstance(config["socket"], str)
    ):
        raise PublisherRefused()
    target = Target.model_validate(config["target"])
    publisher = Publisher(Path(config["socket"]), target)
    if publisher.path.samefile(checker):
        raise PublisherRefused()

    def prepare(item: BoundApprovalItem) -> DraftIntent:
        ref = item.target_ref
        if ref is None or len(ref.changed_paths) != 1:
            raise PublisherRefused()
        source = Source(
            repo=ref.repo,
            branch=ref.branch,
            base_commit=ref.base_commit,
            commit=ref.commit,
            path=ref.changed_paths[0],
            diff_sha256=item.bound_digests["repair.diff"],
            replacement_sha256=item.bound_digests["repair.replacement"],
            approval_id=item.id,
            revision=item.revision(),
        )

        async def send(operation: DraftOperation) -> DraftReply:
            try:
                reply = await publisher.call(operation, source)
            except PublisherRefused:
                return DraftReply("unknown")
            url = None
            if target.mode == "github" and reply.number is not None:
                url = (
                    f"https://github.com/{target.owner}/{target.repository}"
                    f"/pull/{reply.number}"
                )
            return DraftReply(reply.status, reply.number, url)

        return DraftIntent(
            intent_digest(target, source),
            str(target.repository_id),
            str(target.bot_account_id),
            send,
        )

    return DraftPublisher(
        {key: str(value) for key, value in target.model_dump(mode="json").items()},
        prepare,
    )
