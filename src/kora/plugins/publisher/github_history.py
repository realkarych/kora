import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictInt, StrictStr

from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.plugins.publisher.live import (
    Exchange,
    Response,
    Unproven,
    dedup_marker,
    marker,
    obj,
    result,
)
from kora.protocols.boundary import BoundaryModel
from kora.protocols.publisher import GitHubIssueTarget, PublicationIntent

PAGE_SIZE = 100
MAX_PAGES = 32
ALIASES = "abcd"


class IssueNode(BoundaryModel):
    kind: Literal["Issue"] = Field(alias="__typename")
    fullDatabaseId: Annotated[StrictStr, Field(pattern=r"^[1-9][0-9]{0,18}$")]
    number: Annotated[StrictInt, Field(gt=0, le=2147483647)]
    createdAt: StrictStr
    body: StrictStr


class PageInfo(BoundaryModel):
    hasNextPage: StrictBool
    endCursor: Annotated[StrictStr, Field(pattern=r"^[!-~]{1,1024}$")] | None


class IssuePage(BoundaryModel):
    totalCount: Annotated[StrictInt, Field(ge=0, le=PAGE_SIZE * MAX_PAGES)]
    pageInfo: PageInfo
    nodes: list[IssueNode] = Field(max_length=PAGE_SIZE)


@dataclass(frozen=True, slots=True, repr=False)
class Candidate:
    number: int
    identifier: int
    body_digest: bytes
    prior: bool


def repository(
    response: Response, target: GitHubIssueTarget, fields: tuple[str, ...]
) -> JsonObject:
    envelope = result(response)
    if response.has_link or envelope.keys() != {"data"}:
        raise Unproven
    data = obj(envelope["data"])
    repo = obj(data.get("repository"))
    if (
        data.keys() != {"repository"}
        or repo.keys() != {"fullDatabaseId", "nameWithOwner", *fields}
        or repo["fullDatabaseId"] != target.repository_id
        or repo["nameWithOwner"] != target.repo
    ):
        raise Unproven
    return repo


@dataclass(slots=True, repr=False)
class Scan:
    wanted: str
    dedup: str | None
    total: int | None = None
    created: datetime | None = None
    numbers: set[int] = field(default_factory=set[int])
    identifiers: set[str] = field(default_factory=set[str])
    cursors: set[str] = field(default_factory=set[str])
    after: str | None = None
    found: Candidate | None = None

    def inspect(self, node: IssueNode) -> None:
        if not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", node.createdAt
        ):
            raise Unproven
        created = datetime.fromisoformat(node.createdAt)
        if (
            (self.created is not None and created < self.created)
            or node.number in self.numbers
            or node.fullDatabaseId in self.identifiers
        ):
            raise Unproven
        self.created = created
        self.numbers.add(node.number)
        self.identifiers.add(node.fullDatabaseId)
        current = self.wanted in node.body
        if current or (self.dedup and self.dedup in node.body):
            if self.found is not None:
                raise Unproven
            self.found = Candidate(
                node.number,
                int(node.fullDatabaseId),
                sha256(node.body.encode()).digest(),
                prior=not current,
            )

    def consume(self, raw: JsonObject) -> bytes:
        page = IssuePage.model_validate(raw)
        if self.total is None:
            self.total = page.totalCount
        remaining = self.total - len(self.numbers)
        info = page.pageInfo
        if (
            page.totalCount != self.total
            or len(page.nodes) != min(PAGE_SIZE, remaining)
            or info.hasNextPage != (remaining > PAGE_SIZE)
            or (info.endCursor is None) != (self.total == 0)
            or (info.endCursor is not None and info.endCursor in self.cursors)
        ):
            raise Unproven
        if info.endCursor is not None:
            self.cursors.add(info.endCursor)
        for node in page.nodes:
            self.inspect(node)
        self.after = info.endCursor if info.hasNextPage else None
        return sha256(canonical_bytes(raw)).digest()


async def issue_candidate(
    host: Exchange,
    target: GitHubIssueTarget,
    intent: PublicationIntent,
    guard: Callable[[], None],
) -> Candidate | None:
    owner, name = target.repo.split("/")
    wanted = marker("intent", intent.digest())
    dedup = dedup_marker(intent.dedup_key) if intent.dedup_key else None
    first = Scan(wanted, dedup)
    starts: list[str | None] = []
    digests: list[bytes] = []
    for _ in range(MAX_PAGES):
        guard()
        starts.append(first.after)
        repo = repository(
            await host.issue_history(owner, name, first.after), target, ("issues",)
        )
        digests.append(first.consume(obj(repo["issues"])))
        del repo
        if first.after is None:
            break
    else:
        raise Unproven

    second = Scan(wanted, dedup)
    for offset in range(0, len(starts), len(ALIASES)):
        guard()
        batch = tuple(starts[offset : offset + len(ALIASES)])
        aliases = tuple(ALIASES[: len(batch)])
        repo = repository(
            await host.recheck_issues(owner, name, batch), target, aliases
        )
        for index, alias in enumerate(aliases, offset):
            if (
                starts[index] != second.after
                or second.consume(obj(repo[alias])) != digests[index]
            ):
                raise Unproven
        del repo
    if second.after is not None or second.found != first.found:
        raise Unproven
    return second.found
