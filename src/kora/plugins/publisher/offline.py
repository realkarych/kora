from dataclasses import dataclass, field
from hashlib import sha256

from kora.protocols.metadata import ProtocolName, ProviderMetadata
from kora.protocols.publisher import (
    Binding,
    ConfluenceTarget,
    Destination,
    GitHubIssueTarget,
    PublicationIntent,
    Publisher,
    PublisherRefused,
    PublisherReply,
    RepositoryIdentity,
    RepositoryTarget,
    TelegramTarget,
    external_link,
)


@dataclass(frozen=True, slots=True)
class Draft:
    target: RepositoryTarget
    branch: str
    head_sha: str
    number: int
    draft: bool = True
    open: bool = True


@dataclass(frozen=True, slots=True, repr=False)
class Page:
    target: ConfluenceTarget | GitHubIssueTarget
    marker: str
    content: bytes
    number: int


@dataclass(slots=True, repr=False)
class Simulation:
    target: Destination
    base_sha: str | None = None
    commits: dict[str, tuple[str, str]] = field(
        default_factory=dict[str, tuple[str, str]]
    )
    branches: dict[str, str] = field(default_factory=dict[str, str])
    requests: list[Draft] = field(default_factory=list[Draft])
    pages: list[Page] = field(default_factory=list[Page])
    messages: list[tuple[str, bytes]] = field(default_factory=list[tuple[str, bytes]])
    paginated: bool = False
    readable: bool = True

    def binding(self) -> Binding:
        return Binding(
            self.target,
            ProviderMetadata(
                ProtocolName.PUBLISHER,
                self.target.name.split(":")[0],
                self.prepare,
                {"type": "object", "properties": {}, "additionalProperties": False},
                "1",
            ),
        )

    def prepare(self, intent: PublicationIntent, payload: bytes) -> Publisher:
        if (
            self.target != intent.target
            or sha256(payload).hexdigest() != intent.artifact_digest
        ):
            raise PublisherRefused()
        if isinstance(self.target, RepositoryTarget):
            return DraftRequests(self, intent, self.target)
        if isinstance(self.target, ConfluenceTarget | GitHubIssueTarget):
            return MarkedPublication(self, intent, self.target, payload)
        return Telegram(self, intent, self.target, payload)


@dataclass(frozen=True, slots=True, repr=False)
class Adapter:
    host: Simulation
    intent: PublicationIntent

    def reply(self, status: str, number: int | None = None) -> PublisherReply:
        target = self.intent.target
        success = status in ("published", "created", "observed")
        return PublisherReply.model_validate(
            {
                "status": status,
                "intent_digest": self.intent.digest(),
                "number": number,
                "url": None if number is None else external_link(target, number),
                "head_sha": self.intent.commit if success else None,
                "account_id": target.account_id
                if success and isinstance(target, RepositoryIdentity)
                else None,
            }
        )


@dataclass(frozen=True, slots=True, repr=False)
class DraftRequests(Adapter):
    target: RepositoryTarget

    def history(self) -> list[Draft]:
        return [row for row in self.host.requests if row.branch == self.intent.branch]

    async def publish_ref(self) -> PublisherReply:
        intent, host = self.intent, self.host
        if (
            intent.commit is None
            or intent.base_commit is None
            or host.base_sha != intent.base_commit
            or host.commits.get(intent.commit)
            != (intent.base_commit, intent.artifact_digest)
            or intent.branch in host.branches
            or intent.branch == self.target.base_branch
        ):
            return self.reply("refused")
        host.branches[intent.branch] = intent.commit
        return self.reply("published")

    def readable(self) -> bool:
        return (
            self.host.readable
            and not self.host.paginated
            and self.host.base_sha == self.intent.base_commit
            and self.host.branches.get(self.intent.branch) == self.intent.commit
        )

    async def create_request(self) -> PublisherReply:
        if not self.readable() or self.history() or self.intent.commit is None:
            return self.reply("refused")
        number = len(self.host.requests) + 1
        self.host.requests.append(
            Draft(self.target, self.intent.branch, self.intent.commit, number)
        )
        return self.reply("created", number)

    async def lookup_readonly(self) -> PublisherReply:
        history = self.history()
        if not self.readable() or len(history) != 1:
            return self.reply("unknown")
        row = history[0]
        if (
            row.target != self.target
            or not row.open
            or not row.draft
            or row.head_sha != self.intent.commit
        ):
            return self.reply("unknown")
        return self.reply("observed", row.number)


@dataclass(frozen=True, slots=True, repr=False)
class MarkedPublication(Adapter):
    target: ConfluenceTarget | GitHubIssueTarget
    payload: bytes

    def history(self) -> list[Page]:
        return [page for page in self.host.pages if page.marker == self.intent.digest()]

    async def publish_once(self) -> PublisherReply:
        if not self.host.readable or self.host.paginated or self.history():
            return self.reply("refused")
        number = len(self.host.pages) + 1
        self.host.pages.append(
            Page(self.target, self.intent.digest(), self.payload, number)
        )
        return self.reply("created", number)

    async def lookup_readonly(self) -> PublisherReply:
        pages = self.history()
        if (
            not self.host.readable
            or self.host.paginated
            or len(pages) != 1
            or pages[0].target != self.target
            or pages[0].content != self.payload
        ):
            return self.reply("unknown")
        return self.reply("observed", pages[0].number)


@dataclass(frozen=True, slots=True, repr=False)
class Telegram(Adapter):
    target: TelegramTarget
    payload: bytes

    async def publish_once(self) -> PublisherReply:
        if not self.payload or len(self.payload) > self.target.max_bytes:
            return self.reply("refused")
        self.payload.decode("utf-8")
        self.host.messages.append((self.target.chat_id, self.payload))
        return self.reply("created", len(self.host.messages))

    async def lookup_readonly(self) -> PublisherReply:
        return self.reply("unknown")
