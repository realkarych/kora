import asyncio
import re
from base64 import b64decode
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha1
from typing import Annotated, Literal, Self

from pydantic import Field, StrictStr, model_validator

from kora.ir.json import JsonObject, JsonValue
from kora.ir.vcs_ref_json import decode_strict_json
from kora.plugins.publisher.live import (
    Exchange,
    GitHub,
    Unproven,
    dedup_marker,
    matches,
    obj,
    page,
    result,
)
from kora.protocols.boundary import BoundaryModel
from kora.protocols.publisher import PublisherRefused, PublisherReply, RepositoryTarget

ObjectId = Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{40}$")]
MAX_BYTES = 8 * 1024 * 1024
_DISPLAY_PATH = re.compile(
    r"(?:\.?[a-z0-9]+(?:[-_][a-z0-9]+)*/)*\.?[a-z0-9]+(?:[-_.][a-z0-9]+)*",
    re.ASCII | re.IGNORECASE,
)
_UNSAFE_REFERENCE = re.compile(
    r"www\.|gh-[0-9]|[0-7][0-9a-hjkmnp-tv-z]{25}",
    re.ASCII | re.IGNORECASE,
)


def _displayable(path: str) -> bool:
    return (
        len(path) <= 96
        and _DISPLAY_PATH.fullmatch(path) is not None
        and _UNSAFE_REFERENCE.search(path) is None
    )


def _files(count: int) -> str:
    return f"{count} file" if count == 1 else f"{count} files"


def git_id(kind: str, data: bytes) -> str:
    return sha1(
        f"{kind} {len(data)}\0".encode() + data, usedforsecurity=False
    ).hexdigest()


class Signature(BoundaryModel):
    name: Annotated[StrictStr, Field(min_length=1, max_length=128)]
    email: Annotated[StrictStr, Field(min_length=1, max_length=254)]
    date: Annotated[StrictStr, Field(pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")]

    def line(self) -> str:
        if any(
            not value.isprintable() or "<" in value or ">" in value
            for value in (self.name, self.email)
        ):
            raise PublisherRefused()
        seconds = int(datetime.fromisoformat(self.date).timestamp())
        return f"{self.name} <{self.email}> {seconds} +0000"


class Change(BoundaryModel):
    path: Annotated[StrictStr, Field(min_length=1, max_length=1024)]
    mode: Literal["100644", "100755"]
    content: StrictStr | None

    @model_validator(mode="after")
    def check_path(self) -> Self:
        if (
            not self.path.isprintable()
            or "\\" in self.path
            or any(
                part.casefold() in ("", ".", "..", ".git")
                for part in self.path.split("/")
            )
        ):
            raise PublisherRefused()
        return self


class VerifiedCommit(BoundaryModel):
    base_commit: ObjectId
    tree: ObjectId
    message: Annotated[StrictStr, Field(min_length=1, max_length=16384)]
    author: Signature
    committer: Signature
    changes: tuple[Change, ...] = Field(min_length=1, max_length=256)
    title: Annotated[StrictStr, Field(min_length=1, max_length=256)] = (
        "Review checked changes"
    )
    body: Annotated[StrictStr, Field(max_length=65000)] = ""

    @property
    def commit(self) -> str:
        raw = (
            f"tree {self.tree}\nparent {self.base_commit}\n"
            f"author {self.author.line()}\n"
            f"committer {self.committer.line()}\n\n{self.message}"
        )
        return git_id("commit", raw.encode())

    @model_validator(mode="after")
    def check_content(self) -> Self:
        paths = {entry.path for entry in self.changes}
        if (
            len(paths) != len(self.changes)
            or not self.title.isprintable()
            or not self.title.strip()
            or "<!-- kora:" in self.body
        ):
            raise PublisherRefused()
        size = 0
        for entry in self.changes:
            if entry.content is not None:
                size += len(b64decode(entry.content, validate=True))
        if size > MAX_BYTES:
            raise PublisherRefused()
        return self


def ref_sha(item: JsonObject, branch: str) -> str:
    target = obj(item.get("object"))
    sha = target.get("sha")
    if (
        item.get("ref") != "refs/heads/" + branch
        or target.get("type") != "commit"
        or not isinstance(sha, str)
        or re.fullmatch("[0-9a-f]{40}", sha) is None
    ):
        raise Unproven
    return sha


@dataclass(frozen=True, slots=True, repr=False)
class DraftLookup:
    api: GitHub
    target: RepositoryTarget

    def draft(
        self,
        item: JsonObject,
        status: Literal["created", "observed"],
        *,
        prior: bool = False,
    ) -> PublisherReply:
        head, base = obj(item.get("head")), obj(item.get("base"))
        sha = head.get("sha")
        repo = int(self.target.repository_id)
        intent = self.api.intent
        if (
            item.get("draft") is not True
            or item.get("state") != "open"
            or item.get("merged_at") is not None
            or item.get("merged", False) is not False
            or not matches(obj(head.get("repo")).get("id"), repo)
            or not matches(obj(base.get("repo")).get("id"), repo)
            or head.get("ref") != intent.branch
            or not isinstance(sha, str)
            or re.fullmatch("[0-9a-f]{40}", sha) is None
            or (not prior and sha != intent.commit)
            or base.get("ref") != self.target.base_branch
        ):
            raise Unproven
        if intent.dedup_key:
            body = item.get("body")
            if (
                not isinstance(body, str)
                or body.splitlines().count(dedup_marker(intent.dedup_key)) != 1
            ):
                raise Unproven
        return self.api.confirmed(status, self.api.number(item), head_sha=sha)

    async def history(
        self, host: Exchange, *, all_bases: bool = False
    ) -> list[JsonObject]:
        query = {
            "state": "all",
            "head": self.target.repo.split("/")[0] + ":" + self.api.intent.branch,
            "per_page": "100",
        }
        if not all_bases:
            query["base"] = self.target.base_branch
        return page(await host.get(self.api.root + "/pulls", query))

    async def lookup_readonly(self) -> PublisherReply:
        async def lookup(host: Exchange) -> PublisherReply:
            history = await self.history(host)
            if len(history) != 1:
                raise Unproven
            return self.draft(history[0], "observed")

        return await self.api.run({"pull_requests": "read"}, lookup, readonly=True)

    async def find_existing_by_dedup_key(self, dedup_key: str) -> PublisherReply | None:
        if not dedup_key or dedup_key != self.api.intent.dedup_key:
            raise PublisherRefused()

        async def lookup(host: Exchange) -> PublisherReply | None:
            history = await self.history(host, all_bases=True)
            if not history:
                return None
            if len(history) != 1:
                raise Unproven
            return self.draft(history[0], "observed", prior=True)

        return await self.api.run({"pull_requests": "read"}, lookup, readonly=True)


@dataclass(frozen=True, slots=True, repr=False)
class GitHubPR(DraftLookup):
    payload: VerifiedCommit
    attempted: asyncio.Event = field(default_factory=asyncio.Event, init=False)

    @classmethod
    def prepare(
        cls, api: GitHub, target: RepositoryTarget, payload: bytes
    ) -> "GitHubPR":
        try:
            commit = VerifiedCommit.model_validate(
                decode_strict_json(payload, MAX_BYTES * 2, 8)
            )
            sha = commit.commit
        except ValueError:
            raise PublisherRefused() from None
        if (
            target.kind != "github"
            or commit.base_commit != api.intent.base_commit
            or sha != api.intent.commit
        ):
            raise PublisherRefused()
        return cls(api, target, commit)

    async def branches(self, host: Exchange, *, exists: bool) -> None:
        root = self.api.root
        refs = root + "/git/ref/heads/"
        base = self.target.base_branch
        head = self.api.intent.branch
        tip = ref_sha(result(await host.get(refs + base)), base)
        pinned = self.payload.base_commit
        if tip != pinned:
            comparison = result(
                await host.get(f"{root}/compare/{pinned}...{tip}", {"per_page": "1"})
            )
            if (
                comparison.get("status") != "ahead"
                or obj(comparison.get("base_commit")).get("sha") != pinned
                or obj(comparison.get("merge_base_commit")).get("sha") != pinned
            ):
                raise PublisherRefused()
        response = await host.get(refs + head)
        if exists:
            if ref_sha(result(response), head) != self.api.intent.commit:
                raise Unproven
        elif response.status != 404:
            raise PublisherRefused()

    async def upload(self, host: Exchange) -> None:
        root = self.api.root + "/git"
        data = self.payload
        original = result(await host.get(root + "/commits/" + data.base_commit))
        tree = obj(original.get("tree")).get("sha")
        if (
            original.get("sha") != data.base_commit
            or not isinstance(tree, str)
            or not re.fullmatch("[0-9a-f]{40}", tree)
            or tree == data.tree
        ):
            raise PublisherRefused()
        entries: list[JsonValue] = []
        for change in data.changes:
            sha = None
            if change.content is not None:
                sha = git_id("blob", b64decode(change.content, validate=True))
                blob = result(
                    await host.post(
                        root + "/blobs",
                        {"encoding": "base64", "content": change.content},
                    ),
                    201,
                )
                if blob.get("sha") != sha:
                    raise Unproven
            entries.append(
                {"path": change.path, "type": "blob", "mode": change.mode, "sha": sha}
            )
        changed = result(
            await host.post(root + "/trees", {"base_tree": tree, "tree": entries}), 201
        )
        if changed.get("sha") != data.tree:
            raise Unproven
        commit = result(
            await host.post(
                root + "/commits",
                {
                    "tree": data.tree,
                    "message": data.message,
                    "parents": [data.base_commit],
                    "author": data.author.model_dump(),
                    "committer": data.committer.model_dump(),
                },
            ),
            201,
        )
        parents = commit.get("parents")
        if (
            commit.get("sha") != self.api.intent.commit
            or obj(commit.get("tree")).get("sha") != data.tree
            or not isinstance(parents, list)
            or len(parents) != 1
            or obj(parents[0]).get("sha") != data.base_commit
        ):
            raise Unproven

    async def _publish(self, host: Exchange) -> PublisherReply:
        await self.branches(host, exists=False)
        await self.upload(host)
        await self.api.repository(host)
        await self.branches(host, exists=False)
        intent = self.api.intent
        posted = result(
            await host.post(
                self.api.root + "/git/refs",
                {
                    "ref": "refs/heads/" + intent.branch,
                    "sha": intent.commit,
                },
            ),
            201,
        )
        if ref_sha(posted, intent.branch) != intent.commit:
            raise Unproven
        await self.branches(host, exists=True)
        return self.api.confirmed("published")

    async def publish_ref(self) -> PublisherReply:
        return await self.api.run({"contents": "write"}, self._publish)

    def draft_text(self) -> tuple[str, str]:
        if self.payload.model_fields_set & {"title", "body"}:
            return self.payload.title, self.payload.body
        changes = sorted(self.payload.changes, key=lambda change: change.path)
        deleted = sum(change.content is None for change in changes)
        written = len(changes) - deleted
        counts = ", ".join(
            f"{_files(count)} {status}"
            for count, status in ((written, "written"), (deleted, "deleted"))
            if count
        )
        head = self.payload.commit[:8]
        body = f"Base {self.payload.base_commit[:8]} → head {head}\n\n{counts}."
        if not all(_displayable(change.path) for change in changes):
            return f"Review changes to {_files(len(changes))} ({head})", body
        first = changes[0].path
        title = f"Review changes to {first}"
        if len(changes) > 1:
            title += f" (+{_files(len(changes) - 1)})"
        elif deleted:
            title = f"Review deletion of {first}"
        lines = [
            f"- {change.path} ({'deleted' if change.content is None else 'written'})"
            for change in changes
        ]
        return title, body + "\n\n" + "\n".join(lines)

    async def _create(self, host: Exchange) -> PublisherReply:
        await self.branches(host, exists=True)
        history = await self.history(host, all_bases=True)
        if len(history) > 1:
            raise Unproven
        if history:
            return self.draft(history[0], "observed")
        if self.attempted.is_set():
            raise Unproven
        self.attempted.set()
        title, body = self.draft_text()
        created = result(
            await host.post(
                self.api.root + "/pulls",
                {
                    "title": title,
                    "body": body + "\n\n" + self.api.markers,
                    "head": self.api.intent.branch,
                    "base": self.target.base_branch,
                    "draft": True,
                },
            ),
            201,
        )
        return self.draft(created, "created")

    async def create_request(self) -> PublisherReply:
        return await self.api.run(
            {"contents": "read", "pull_requests": "write"}, self._create
        )
