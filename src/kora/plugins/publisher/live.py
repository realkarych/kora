import asyncio
import os
import re
import ssl
import stat
from collections.abc import Awaitable, Callable, Generator, Mapping
from contextlib import AbstractAsyncContextManager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal, Protocol, TypeVar

import certifi
from pydantic import Field, StrictInt, StrictStr

from kora.ir.json import JsonObject, JsonValue
from kora.ir.vcs_ref_json import decode_strict_json
from kora.observability import ProcessDiagnostics, SecretAdmissionError
from kora.protocols.boundary import BoundaryModel
from kora.protocols.errors import KoraProtocolError
from kora.protocols.metadata import ProtocolName, ProviderMetadata
from kora.protocols.publisher import (
    Binding,
    Destination,
    GitHubIssueTarget,
    Mention,
    PublicationIntent,
    Publisher,
    PublisherRefused,
    PublisherReply,
    RepositoryTarget,
    TelegramTarget,
    UnsupportedLiveProviderError,
    external_link,
)
from kora.protocols.secret_value import (
    MAX_TRANSFER_BYTES,
    TRANSFER_SCOPE_KEY,
    SecretRevealRefused,
    SecretScope,
    SecretTransfer,
    SecretValue,
)

GITHUB = "https://api.github.com"
GITHUB_TIMEOUT = 45
TELEGRAM = "https://api.telegram.org"
MAX_CONFIG = 262144
Outcome = TypeVar("Outcome", bound=PublisherReply | None)
HostId = Annotated[StrictInt, Field(gt=0, le=2**63 - 1)]


class Response(Protocol):
    @property
    def status(self) -> int: ...

    @property
    def value(self) -> JsonValue: ...

    @property
    def has_link(self) -> bool: ...

    @property
    def links(self) -> tuple[str, ...]: ...


class Exchange(Protocol):
    async def get(
        self, path: str, query: Mapping[str, str] | None = None
    ) -> Response: ...

    async def post(self, path: str, body: JsonObject) -> Response: ...

    async def issue_history(
        self, owner: str, name: str, after: str | None
    ) -> Response: ...

    async def recheck_issues(
        self, owner: str, name: str, starts: tuple[str | None, ...]
    ) -> Response: ...


ExchangeFactory = Callable[
    [str, ssl.SSLContext, SecretValue], AbstractAsyncContextManager[Exchange]
]
GhExchange = Callable[
    [ssl.SSLContext, SecretScope], AbstractAsyncContextManager[Exchange]
]


class GhConfig(BoundaryModel):
    hostname: Literal["github.com"]
    user: Mention
    executable: Annotated[StrictStr, Field(min_length=1, max_length=4096)]
    operations: tuple[Literal["issues", "mentions", "drafts"], ...] = Field(
        min_length=1, max_length=2
    )

    def check(self, target: Destination) -> None:
        allowed = {"issues"}
        if isinstance(target, GitHubIssueTarget):
            if target.notify_mentions:
                allowed.add("mentions")
        elif isinstance(target, RepositoryTarget) and target.kind == "github":
            allowed = {"drafts"}
        else:
            raise PublisherRefused()
        if (
            not target.personal_direct
            or len(self.operations) != len(allowed)
            or set(self.operations) != allowed
        ):
            raise PublisherRefused()


@dataclass(frozen=True, slots=True, repr=False)
class GhAccess:
    config: GhConfig
    exchange: GhExchange
    lifetime: SecretScope


@dataclass(frozen=True, slots=True)
class GitHubTools:
    exchange: ExchangeFactory
    transport_error: type[Exception]
    assertion: Callable[[SecretValue, str, datetime], str] | None = None
    gh: Callable[[GhConfig, ExchangeFactory], GhExchange] | None = None


class App(BoundaryModel):
    app_id: HostId
    client_id: Annotated[StrictStr, Field(pattern=r"^[A-Za-z0-9_.-]{1,128}$")]
    installation_id: HostId


@dataclass(frozen=True, slots=True, repr=False)
class Endpoint:
    origin: str
    tls: ssl.SSLContext

    @classmethod
    def checked(
        cls, official: str, api_origin: str | None, tls: ssl.SSLContext | None
    ) -> "Endpoint":
        if api_origin in (None, official) and tls is None:
            return cls(official, ssl.create_default_context(cafile=certifi.where()))
        loopback = re.fullmatch(
            r"https://127\.0\.0\.1:([1-9][0-9]{0,4})", api_origin or ""
        )
        if (
            loopback is None
            or int(loopback[1]) > 65535
            or tls is None
            or tls.verify_mode != ssl.CERT_REQUIRED
            or not tls.check_hostname
        ):
            raise PublisherRefused()
        return cls(loopback[0], tls)


class Unproven(Exception):
    pass


def obj(value: JsonValue) -> JsonObject:
    if not isinstance(value, dict):
        raise Unproven
    return value


def result(response: Response, status: int = 200) -> JsonObject:
    if response.status != status:
        raise Unproven
    return obj(response.value)


def page(response: Response) -> list[JsonObject]:
    items = response.value
    if (
        response.status != 200
        or response.has_link
        or not isinstance(items, list)
        or len(items) > 100
    ):
        raise Unproven
    return [obj(item) for item in items]


def matches(value: JsonValue, expected: int) -> bool:
    return type(value) is int and value == expected


def marker(kind: str, digest: str) -> str:
    return f"<!-- kora:{kind}:{digest} -->"


def dedup_marker(key: str) -> str:
    return marker("dedup", sha256(key.encode()).hexdigest())


@dataclass(frozen=True, slots=True, repr=False)
class GitHub:
    intent: PublicationIntent
    target: RepositoryTarget | GitHubIssueTarget
    endpoint: Endpoint
    secret: SecretValue | GhAccess
    app: App | None
    tools: GitHubTools
    diagnostics: ProcessDiagnostics

    @property
    def root(self) -> str:
        return "/repos/" + self.target.repo

    @property
    def markers(self) -> str:
        body = marker("intent", self.intent.digest())
        if self.intent.dedup_key:
            body += "\n" + dedup_marker(self.intent.dedup_key)
        return body

    def number(self, item: JsonObject) -> int:
        number = item.get("number")
        if (
            type(number) is not int
            or not 0 < number <= 2147483647
            or item.get("html_url") != external_link(self.target, number)
            or not self.opener(item)
        ):
            raise Unproven
        return number

    def opener(self, item: JsonObject) -> bool:
        return matches(obj(item.get("user")).get("id"), int(self.target.account_id))

    def confirmed(
        self,
        status: Literal["created", "published", "observed"],
        number: int | None = None,
        *,
        head_sha: str | None = None,
    ) -> PublisherReply:
        return PublisherReply(
            status=status,
            intent_digest=self.intent.digest(),
            number=number,
            url=external_link(self.target, number) if number is not None else None,
            account_id=self.target.account_id,
            head_sha=head_sha if head_sha is not None else self.intent.commit,
        )

    async def installation(
        self, app: App, permissions: JsonObject, scope: SecretScope
    ) -> SecretValue:
        sign = self.tools.assertion
        if sign is None or not isinstance(self.secret, SecretValue):
            raise PublisherRefused()
        endpoint = self.endpoint
        jwt = scope.admit(sign(self.secret, app.client_id, datetime.now(UTC)))
        path = f"/app/installations/{app.installation_id}"
        repo_id = int(self.target.repository_id)
        async with self.tools.exchange(endpoint.origin, endpoint.tls, jwt) as host:
            identity = result(await host.get("/app"))
            installation = result(await host.get(path))
            if (
                not matches(identity.get("id"), app.app_id)
                or identity.get("client_id") != app.client_id
                or not matches(installation.get("id"), app.installation_id)
                or not matches(installation.get("app_id"), app.app_id)
                or installation.get("target_type") not in ("User", "Organization")
                or installation.get("suspended_at", False) is not None
            ):
                raise PublisherRefused()
            minted = result(
                await host.post(
                    path + "/access_tokens",
                    {
                        "repository_ids": [repo_id],
                        "permissions": permissions,
                    },
                ),
                201,
            )
        token, expiry = minted.get("token"), minted.get("expires_at")
        if (
            not isinstance(token, str)
            or len(token) > MAX_TRANSFER_BYTES
            or re.fullmatch(r"ghs_[A-Za-z0-9._~+/-]+=*", token) is None
            or minted.get("permissions") != permissions
            or minted.get("repository_selection", "selected") != "selected"
            or not isinstance(expiry, str)
        ):
            raise PublisherRefused()
        credential = scope.admit(token)
        repositories = minted.get("repositories")
        if "repositories" not in minted:
            async with self.tools.exchange(
                endpoint.origin, endpoint.tls, credential
            ) as host:
                response = await host.get(
                    "/installation/repositories", {"per_page": "2"}
                )
                visible = result(response)
                if response.has_link or not matches(visible.get("total_count"), 1):
                    raise PublisherRefused()
                repositories = visible.get("repositories")
        until = datetime.fromisoformat(expiry)
        if (
            not isinstance(repositories, list)
            or len(repositories) != 1
            or not matches(obj(repositories[0]).get("id"), repo_id)
            or until.tzinfo is None
            or not timedelta() < until - datetime.now(UTC) <= timedelta(minutes=61)
        ):
            raise PublisherRefused()
        return credential

    async def repository(self, host: Exchange) -> None:
        response = await host.get(self.root)
        repo = result(response)
        if (
            not matches(repo.get("id"), int(self.target.repository_id))
            or repo.get("full_name", self.target.repo) != self.target.repo
            or (
                isinstance(self.secret, GhAccess)
                and (response.has_link or "full_name" not in repo)
            )
        ):
            raise PublisherRefused()

    async def connection(
        self, permissions: JsonObject, scope: SecretScope
    ) -> AbstractAsyncContextManager[Exchange]:
        if isinstance(self.secret, GhAccess):
            self.secret.config.check(self.target)
            if (
                self.secret.lifetime.released
                or self.intent.target != self.target
                or self.endpoint.origin != GITHUB
            ):
                raise PublisherRefused()
            if isinstance(self.target, GitHubIssueTarget):
                if permissions not in ({"issues": "read"}, {"issues": "write"}):
                    raise PublisherRefused()
            elif permissions not in (
                {"pull_requests": "read"},
                {"contents": "write"},
                {"contents": "read", "pull_requests": "write"},
            ):
                raise PublisherRefused()
            return self.secret.exchange(self.endpoint.tls, scope)
        credential = (
            self.secret
            if self.app is None
            else await self.installation(
                self.app, {"metadata": "read", **permissions}, scope
            )
        )
        return self.tools.exchange(self.endpoint.origin, self.endpoint.tls, credential)

    async def run(
        self,
        permissions: JsonObject,
        operation: Callable[[Exchange], Awaitable[Outcome]],
        *,
        readonly: bool = False,
    ) -> PublisherReply | Outcome:
        scope = SecretScope(self.diagnostics)
        digest = self.intent.digest()
        try:
            async with asyncio.timeout(GITHUB_TIMEOUT):
                async with await self.connection(permissions, scope) as host:
                    if self.app is None:
                        response = await host.get("/user")
                        user = result(response)
                        if not matches(user.get("id"), int(self.target.account_id)):
                            raise PublisherRefused()
                        if isinstance(self.secret, GhAccess) and (
                            response.has_link
                            or user.get("login") != self.secret.config.user
                        ):
                            raise PublisherRefused()
                    await self.repository(host)
                    return await operation(host)
        except (
            PublisherRefused,
            KoraProtocolError,
            SecretRevealRefused,
            SecretAdmissionError,
        ):
            return PublisherReply(
                intent_digest=digest, status="unknown" if readonly else "refused"
            )
        except (
            self.tools.transport_error,
            TimeoutError,
            OSError,
            Unproven,
            ValueError,
        ):
            return PublisherReply(intent_digest=digest, status="unknown")
        finally:
            scope.release()


class Entry(BoundaryModel):
    target: Destination
    secret: SecretTransfer = Field(repr=False, exclude=True)
    app: App | None = None


class GhEntry(BoundaryModel):
    target: Destination
    gh: GhConfig


def live_binding(
    target: Destination,
    secret: SecretValue | GhAccess,
    diagnostics: ProcessDiagnostics,
    *,
    github: GitHubTools | None = None,
    app: App | None = None,
    api_origin: str | None = None,
    tls: ssl.SSLContext | None = None,
) -> Binding:
    from kora.plugins.publisher.github_issue import GitHubIssue
    from kora.plugins.publisher.github_pr import DraftLookup, GitHubPR
    from kora.plugins.publisher.telegram import Telegram

    if target.kind in ("gitlab", "confluence"):
        raise UnsupportedLiveProviderError()
    if target.name.split(":")[0] != target.kind:
        raise PublisherRefused()
    if isinstance(secret, GhAccess):
        secret.config.check(target)
        if (
            github is None
            or app is not None
            or api_origin is not None
            or tls is not None
        ):
            raise PublisherRefused()
        endpoint = Endpoint.checked(GITHUB, None, None)
    elif isinstance(target, TelegramTarget):
        if app or not secret.is_telegram_bot_token():
            raise PublisherRefused()
        endpoint = Endpoint.checked(TELEGRAM, api_origin, tls)
    else:
        if (
            github is None
            or (app is None and not secret.is_github_pat())
            or (app is not None and github.assertion is None)
        ):
            raise PublisherRefused()
        endpoint = Endpoint.checked(GITHUB, api_origin, tls)

    def prepare(intent: PublicationIntent, payload: bytes) -> Publisher:
        intent = PublicationIntent.model_validate_json(intent.model_dump_json())
        if (
            intent.target != target
            or sha256(payload).hexdigest() != intent.artifact_digest
        ):
            raise PublisherRefused()
        if isinstance(target, TelegramTarget):
            if not isinstance(secret, SecretValue):
                raise PublisherRefused()
            return Telegram(intent, target, endpoint, secret, payload)
        if github is None or not isinstance(
            target, RepositoryTarget | GitHubIssueTarget
        ):
            raise PublisherRefused()
        api = GitHub(intent, target, endpoint, secret, app, github, diagnostics)
        if isinstance(target, GitHubIssueTarget):
            return GitHubIssue.prepare(api, target, payload)
        return GitHubPR.prepare(api, target, payload)

    async def reconcile(intent: PublicationIntent, prior: bool) -> PublisherReply:
        if (
            github is None
            or not isinstance(target, RepositoryTarget)
            or intent.target != target
        ):
            raise PublisherRefused()
        api = GitHub(intent, target, endpoint, secret, app, github, diagnostics)
        reader = DraftLookup(api, target)
        if prior and intent.dedup_key:
            return await reader.find_existing_by_dedup_key(
                intent.dedup_key
            ) or PublisherReply(status="unknown", intent_digest=intent.digest())
        return await reader.lookup_readonly()

    return Binding(
        target,
        ProviderMetadata(
            ProtocolName.PUBLISHER,
            target.kind,
            prepare,
            {"type": "object", "properties": {}, "additionalProperties": False},
            "1",
        ),
        reconcile if isinstance(target, RepositoryTarget) else None,
    )


def _read_entries(path: Path, scope: SecretScope) -> tuple[Entry | GhEntry, ...]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_nlink != 1
            ):
                raise PublisherRefused()
            value = decode_strict_json(file.read(MAX_CONFIG + 1), MAX_CONFIG, 12)
        if not isinstance(value, dict) or value.keys() != {"targets"}:
            raise PublisherRefused()
        items = value["targets"]
        if not isinstance(items, list) or not 1 <= len(items) <= 64:
            raise PublisherRefused()
        entries = tuple(
            GhEntry.model_validate(item)
            if isinstance(item, dict) and "gh" in item
            else Entry.model_validate(item, context={TRANSFER_SCOPE_KEY: scope})
            for item in items
        )
        if len({entry.target.name for entry in entries}) != len(items):
            raise PublisherRefused()
        return entries
    except (OSError, ValueError):
        raise PublisherRefused() from None


@contextmanager
def live_bindings(
    path: Path, diagnostics: ProcessDiagnostics, *, github: GitHubTools | None = None
) -> Generator[dict[str, Binding]]:
    scope = SecretScope(diagnostics)
    try:
        bindings: dict[str, Binding] = {}
        for entry in _read_entries(path, scope):
            if isinstance(entry, GhEntry):
                if github is None or github.gh is None:
                    raise PublisherRefused()
                secret = GhAccess(entry.gh, github.gh(entry.gh, github.exchange), scope)
                app = None
            else:
                secret = entry.secret
                app = entry.app
            bindings[entry.target.name] = live_binding(
                entry.target, secret, diagnostics, github=github, app=app
            )
        yield bindings
    finally:
        scope.release()
