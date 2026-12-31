import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Annotated
from urllib.parse import quote

from pydantic import Field, StrictStr

from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import decode_strict_json
from kora.plugins.publisher.github_history import issue_candidate
from kora.plugins.publisher.live import (
    GITHUB_TIMEOUT,
    Exchange,
    GitHub,
    Unproven,
    dedup_marker,
    marker,
    matches,
    obj,
    page,
    result,
)
from kora.protocols.boundary import BoundaryModel
from kora.protocols.publisher import (
    GitHubIssueTarget,
    Label,
    PublisherRefused,
    PublisherReply,
)


def operation_guard(check: Callable[[], None] | None) -> Callable[[], None]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + GITHUB_TIMEOUT

    def guard() -> None:
        if loop.time() >= deadline:
            raise Unproven
        if check is not None:
            check()

    return guard


class IssuePayload(BoundaryModel):
    title: Annotated[StrictStr, Field(min_length=1, max_length=256)]
    body: Annotated[StrictStr, Field(max_length=65000)]
    labels: tuple[Label, ...] = Field(default=(), max_length=24)


@dataclass(frozen=True, slots=True, repr=False)
class GitHubIssue:
    api: GitHub
    target: GitHubIssueTarget
    payload: IssuePayload
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)
    attempted: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    notified: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    comment_links: list[str] = field(default_factory=list[str], init=False)

    @classmethod
    def prepare(
        cls, api: GitHub, target: GitHubIssueTarget, payload: bytes
    ) -> "GitHubIssue":
        try:
            issue = IssuePayload.model_validate(decode_strict_json(payload, 524288, 4))
        except ValueError:
            raise PublisherRefused() from None
        if (
            not issue.title.isprintable()
            or not issue.title.strip()
            or "<!-- kora:" in issue.body
            or re.search(
                r"(?<![A-Za-z0-9_])@[A-Za-z0-9]", issue.title + "\n" + issue.body
            )
            or len(set(issue.labels)) != len(issue.labels)
            or not set(issue.labels).issubset(target.allowed_labels)
        ):
            raise PublisherRefused()
        return cls(api, target, issue)

    @property
    def path(self) -> str:
        return self.api.root + "/issues"

    @property
    def body(self) -> str:
        return self.payload.body + "\n\n" + self.api.markers

    def verify(self, item: JsonObject, *, prior: bool = False) -> int:
        body = item.get("body")
        if "pull_request" in item or not isinstance(body, str):
            raise Unproven
        if prior:
            key = self.api.intent.dedup_key
            lines = body.splitlines()
            if (
                not key
                or len(lines) < 2
                or body.count("<!-- kora:") != 2
                or re.fullmatch(r"<!-- kora:intent:[a-f0-9]{64} -->", lines[-2]) is None
                or lines[-1] != dedup_marker(key)
            ):
                raise Unproven
        else:
            labels = item.get("labels")
            if (
                body != self.body
                or item.get("title") != self.payload.title
                or not isinstance(labels, list)
                or len(labels) != len(self.payload.labels)
            ):
                raise Unproven
            names = [obj(label).get("name") for label in labels]
            if any(label not in names for label in self.payload.labels):
                raise Unproven
        return self.api.number(item)

    async def history(
        self, host: Exchange, guard: Callable[[], None], *, allow_prior: bool
    ) -> int | None:
        found = await issue_candidate(host, self.target, self.api.intent, guard)
        if found is None:
            return None
        if found.prior and not allow_prior:
            raise Unproven
        guard()
        response = await host.get(f"{self.path}/{found.number}")
        item = result(response)
        body = item.get("body")
        if (
            response.has_link
            or not matches(item.get("id"), found.identifier)
            or not isinstance(body, str)
            or sha256(body.encode()).digest() != found.body_digest
            or self.verify(item, prior=found.prior) != found.number
        ):
            raise Unproven
        return found.number

    async def _publish(
        self, host: Exchange, guard: Callable[[], None]
    ) -> PublisherReply:
        for label in self.payload.labels:
            guard()
            response = await host.get(
                self.api.root + "/labels/" + quote(label, safe="")
            )
            if response.status != 200 or result(response).get("name") != label:
                return PublisherReply(
                    intent_digest=self.api.intent.digest(),
                    status="refused",
                    reason="label_not_found",
                )
        found = await self.history(host, guard, allow_prior=not self.attempted.is_set())
        if found is not None:
            return self.api.confirmed("observed", found)
        if self.attempted.is_set():
            raise Unproven
        guard()
        self.attempted.set()
        item = result(
            await host.post(
                self.path,
                {
                    "title": self.payload.title,
                    "body": self.body,
                    "labels": list(self.payload.labels),
                },
            ),
            201,
        )
        return self.api.confirmed("created", self.verify(item))

    async def publish_once(
        self, *, check: Callable[[], None] | None = None
    ) -> PublisherReply:
        async with self.lock:
            guard = operation_guard(check)
            return await self.api.run(
                {"issues": "write"}, lambda host: self._publish(host, guard)
            )

    async def lookup_readonly(
        self, *, prior: bool = False, check: Callable[[], None] | None = None
    ) -> PublisherReply:
        guard = operation_guard(check)

        async def lookup(host: Exchange) -> PublisherReply:
            number = await self.history(host, guard, allow_prior=prior)
            if number is None:
                raise Unproven
            return self.api.confirmed("observed", number)

        return await self.api.run({"issues": "read"}, lookup, readonly=True)

    async def post_mention_notification(
        self, number: int, *, recipients: tuple[str, ...] | None = None
    ) -> PublisherReply:
        digest = self.api.intent.digest()
        selected = self.target.notify_mentions if recipients is None else recipients
        if (
            not selected
            or not set(selected).issubset(self.target.notify_mentions)
            or len(set(selected)) != len(selected)
            or type(number) is not int
            or not 0 < number <= 2147483647
        ):
            return PublisherReply(intent_digest=digest, status="refused")
        notification = marker("notify", digest)
        text = " ".join("@" + user for user in selected) + "\n\n" + notification
        issue = f"{self.path}/{number}"

        def remember(comment: JsonObject) -> None:
            link = comment.get("html_url")
            identifier = comment.get("id")
            if (
                type(identifier) is int
                and 0 < identifier < 2**63
                and link
                == f"https://github.com/{self.target.repo}/issues/{number}#issuecomment-{identifier}"
            ):
                self.comment_links[:] = [str(link)]

        async def notify(host: Exchange) -> PublisherReply:
            if self.verify(result(await host.get(issue))) != number:
                raise Unproven
            path = issue + "/comments"
            comments = page(await host.get(path, {"per_page": "100"}))
            observed = False
            for comment in comments:
                body = comment.get("body")
                if not isinstance(body, str):
                    raise Unproven
                if notification in body:
                    if observed or body != text or not self.api.opener(comment):
                        raise Unproven
                    remember(comment)
                    observed = True
            if observed:
                return self.api.confirmed("observed", number)
            if self.notified.is_set():
                raise Unproven
            self.notified.set()
            reply = result(await host.post(path, {"body": text}), 201)
            if reply.get("body") != text or not self.api.opener(reply):
                raise Unproven
            remember(reply)
            return self.api.confirmed("created", number)

        async with self.lock:
            return await self.api.run({"issues": "write"}, notify)
