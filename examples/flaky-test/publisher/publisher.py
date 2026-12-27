import argparse
import asyncio
import os
import signal
import socket
import ssl
import struct
import sys
from base64 import b64encode
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha1
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

from pydantic import Field, StrictInt, ValidationError

from kora.ir.json import JsonObject, JsonValue
from kora.ir.vcs_ref_json import canonical_bytes, decode_strict_json
from kora.plugins.vcs.git.github_app import (
    CLIENT_ID,
    INSTALLATION_TOKEN,
    assertion,
    exact_repository,
    response_object,
    valid_expiry,
)
from kora.plugins.vcs.git.github_http import (
    GitHubExchange,
    GitHubTransportError,
    HostResponse,
    github_exchange,
)
from kora.plugins.vcs.git.github_model import (
    API_ORIGIN,
    LOGIN,
    MAX_HOST_ID,
    WEB_ORIGIN,
    GitHubConfiguration,
    api_permissions,
    bound_id,
    identity_of,
    opener,
    ref_matches,
    repository_id,
)
from kora.plugins.vcs.git.local_candidate import (
    LocalCandidateError,
    LocalCandidateRepository,
)
from kora.plugins.vcs.git.plans import is_object_id
from kora.protocols.boundary import BoundaryModel
from kora.protocols.errors import KoraProtocolError
from kora.protocols.secret_value import MAX_TRANSFER_BYTES
from kora.runner import peers
from kora.runner.filesystem import (
    DirectoryAnchor,
    FilesystemError,
    open_private_file,
    require_local_filesystem,
    require_private_acl,
)
from kora.runner.identity import NativeIdentityReader
from kora.standalone.repair_publisher import (
    Commit,
    Operation,
    Reply,
    Request,
    Source,
    Status,
    Target,
)

Exchange = Callable[
    [str, ssl.SSLContext, str], AbstractAsyncContextManager[GitHubExchange]
]
LIMIT = 16 * 1024
MAX_ATTEMPTS = 1024


class Settings(BoundaryModel):
    repo: str
    base_commit: Commit
    path: str
    target: Target
    directory: str


class GitHubSettings(Settings):
    client_id: str
    private_key_file: str


class SimulationSettings(Settings):
    port: Annotated[StrictInt, Field(ge=1, le=65535)]
    ca_file: str


def answer(request: Request, status: Status, number: int | None = None) -> bytes:
    success = status in ("published", "created", "observed")
    reply = Reply(
        version=1,
        nonce=request.nonce,
        intent_sha256=request.intent_sha256,
        status=status,
        number=number,
        account_id=request.target.bot_account_id if success else None,
    )
    return canonical_bytes(reply.model_dump(mode="json")) + b"\n"


class Unproven(Exception):
    pass


def read_key(settings: GitHubSettings) -> str:
    path = Path(settings.private_key_file)
    if (
        not CLIENT_ID.fullmatch(settings.client_id)
        or not path.is_absolute()
        or path.resolve(strict=True) != path
        or path.is_relative_to(Path(settings.directory).resolve(strict=True))
        or any(
            os.path.lexists(parent / ".git")
            or ((parent / "HEAD").is_file() and (parent / "objects").is_dir())
            for parent in path.parents
        )
    ):
        raise ValueError
    with closing(DirectoryAnchor.open_path(path.parent, stable_placement=True)) as root:
        descriptor = open_private_file(root, path.name, os.O_RDONLY)
        with os.fdopen(descriptor, "rb") as stream:
            require_local_filesystem(descriptor)
            require_private_acl(descriptor)
            raw = stream.read(MAX_TRANSFER_BYTES + 1)
    if not raw or len(raw) > MAX_TRANSFER_BYTES:
        raise ValueError
    return raw.decode("ascii")


def permissions(operation: Operation) -> dict[str, str]:
    if operation == "lookup":
        return api_permissions("historical")
    if operation == "publish":
        return {**api_permissions("precreate"), "contents": "write"}
    return {**api_permissions("create"), "contents": "read"}


def git_id(kind: str, data: bytes) -> str:
    raw = f"{kind} {len(data)}\0".encode() + data
    return sha1(raw, usedforsecurity=False).hexdigest()


def object_at(response: HostResponse, status: int) -> JsonObject:
    if response.has_link:
        raise Unproven
    return response_object(response, status)


def tree_of(commit: JsonObject, expected: str) -> str:
    tree = commit.get("tree")
    if commit.get("sha") != expected or not isinstance(tree, dict):
        raise Unproven
    oid = tree.get("sha")
    if not isinstance(oid, str) or len(oid) != 40 or not is_object_id(oid):
        raise Unproven
    return oid


def check_ref(item: JsonObject, branch: str, commit: str) -> None:
    obj = item.get("object")
    if (
        item.get("ref") != f"refs/heads/{branch}"
        or not isinstance(obj, dict)
        or obj.get("type") != "commit"
        or obj.get("sha") != commit
    ):
        raise Unproven


class App:
    def __init__(self, settings: GitHubSettings) -> None:
        self.target = settings.target
        self.client_id = settings.client_id
        self.key = read_key(settings)
        assertion(self.key, self.client_id, datetime.now(UTC))

    async def mint(
        self,
        operation: Operation,
        connect: Callable[[str], AbstractAsyncContextManager[GitHubExchange]],
    ) -> tuple[str, str]:
        target = self.target
        requested = permissions(operation)
        signed = assertion(self.key, self.client_id, datetime.now(UTC))
        async with connect(signed) as api:
            app = object_at(await api.get("/app"), 200)
            slug = app.get("slug")
            if (
                bound_id(app.get("id"), MAX_HOST_ID) != target.app_id
                or app.get("client_id") != self.client_id
                or not isinstance(slug, str)
                or not LOGIN.fullmatch(slug)
                or "[" in slug
            ):
                raise Unproven
            path = f"/repos/{target.owner}/{target.repository}/installation"
            install = object_at(await api.get(path), 200)
            account = install.get("account")
            if (
                bound_id(install.get("id"), MAX_HOST_ID) != target.installation_id
                or bound_id(install.get("app_id"), MAX_HOST_ID) != target.app_id
                or install.get("app_slug") != slug
                or install.get("client_id", self.client_id) != self.client_id
                or install.get("target_type") not in ("User", "Organization")
                or "suspended_at" not in install
                or install["suspended_at"] is not None
                or not isinstance(account, dict)
                or account.get("login") != target.owner
            ):
                raise Unproven
            minted = object_at(
                await api.post(
                    f"/app/installations/{target.installation_id}/access_tokens",
                    {
                        "repository_ids": [target.repository_id],
                        "permissions": dict(requested),
                    },
                ),
                201,
            )
        token = minted.get("token")
        now = datetime.now(UTC)
        if (
            not isinstance(token, str)
            or len(token) > MAX_TRANSFER_BYTES
            or not INSTALLATION_TOKEN.fullmatch(token)
            or valid_expiry(minted.get("expires_at"), now)
            <= now + timedelta(seconds=30)
            or minted.get("permissions") != requested
            or minted.get("repository_selection", "selected") != "selected"
            or (
                "repositories" in minted
                and not exact_repository(minted["repositories"], target.repository_id)
            )
        ):
            raise Unproven
        return token, f"{slug}[bot]"


async def check_access(
    api: GitHubExchange, config: GitHubConfiguration, login: str
) -> None:
    visible = object_at(
        await api.get("/installation/repositories", {"per_page": "2"}), 200
    )
    count = bound_id(visible.get("total_count"), MAX_HOST_ID)
    if count != 1 or not exact_repository(
        visible.get("repositories"), config.repository_id
    ):
        raise Unproven
    user = object_at(await api.get("/users/" + quote(login, safe="")), 200)
    check_bot(user, config, login)


def check_bot(user: JsonValue, config: GitHubConfiguration, login: str | None) -> None:
    actor = opener(user, config)
    if (
        actor is None
        or actor.kind != "app"
        or (login is not None and actor.display_name != login)
    ):
        raise Unproven


class Remote:
    def __init__(
        self,
        exchange: GitHubExchange,
        config: GitHubConfiguration,
        source: Source,
        login: str | None = None,
    ) -> None:
        self.login = login
        self.api = exchange
        self.config = config
        self.source = source
        self.full_name = f"{config.owner}/{config.repository}"
        self.root = f"/repos/{self.full_name}"

    async def repository(self) -> None:
        item = object_at(await self.api.get(self.root), 200)
        if repository_id(item) != self.config.repository_id or (
            self.login is not None and item.get("full_name") != self.full_name
        ):
            raise Unproven

    async def branches(self, *, exists: bool) -> None:
        prefix = self.root + "/git/ref/heads/"
        base = self.config.base_branch
        current = await self.api.get(prefix + quote(base, safe="/"))
        check_ref(object_at(current, 200), base, self.source.base_commit)
        head = await self.api.get(prefix + self.source.branch)
        if exists:
            check_ref(object_at(head, 200), self.source.branch, self.source.commit)
        elif head.status != 404:
            raise Unproven

    async def history(self) -> list[JsonValue]:
        result = await self.api.get(
            self.root + "/pulls",
            {
                "state": "all",
                "head": f"{self.config.owner}:{self.source.branch}",
                "per_page": "100",
            },
        )
        if (
            result.status != 200
            or result.has_link
            or not isinstance(result.value, list)
        ):
            raise Unproven
        return result.value

    def draft(self, item: JsonValue) -> int:
        repo = self.config.repository_id
        identity = identity_of(item, repo)
        if not isinstance(item, dict) or identity is None:
            raise Unproven
        check_bot(item.get("user"), self.config, self.login)
        url = f"{WEB_ORIGIN}/{self.full_name}/pull/{identity.number}"
        if (
            item.get("draft") is not True
            or item.get("state") != "open"
            or item.get("merged", False) is not False
            or (self.login is not None and item.get("html_url") != url)
            or "merged_at" not in item
            or item["merged_at"] is not None
            or not ref_matches(
                item.get("head"), repo, self.source.branch, self.source.commit
            )
            or not ref_matches(
                item.get("base"), repo, self.config.base_branch, self.source.base_commit
            )
        ):
            raise Unproven
        return identity.number

    async def lookup(self) -> int:
        await self.repository()
        items = await self.history()
        if len(items) != 1:
            raise Unproven
        return self.draft(items[0])

    async def post(self, path: str, body: JsonObject) -> JsonObject:
        return object_at(await self.api.post(self.root + path, body), 201)

    async def create(self) -> int:
        item = await self.post(
            "/pulls",
            {
                "title": "Review the verified local repair",
                "body": "Review the code and test results before merging.",
                "head": self.source.branch,
                "base": self.config.base_branch,
                "draft": True,
            },
        )
        number = self.draft(item)
        if await self.lookup() != number:
            raise Unproven
        return number

    async def publish(self, replacement: bytes) -> None:
        source = self.source
        base = await self.api.get(self.root + "/git/commits/" + source.base_commit)
        original = tree_of(object_at(base, 200), source.base_commit)
        blob = await self.post(
            "/git/blobs",
            {"encoding": "base64", "content": b64encode(replacement).decode("ascii")},
        )
        if blob.get("sha") != git_id("blob", replacement):
            raise Unproven
        changed = await self.post(
            "/git/trees",
            {
                "base_tree": original,
                "tree": [
                    {
                        "path": source.path,
                        "mode": "100644",
                        "type": "blob",
                        "sha": blob["sha"],
                    }
                ],
            },
        )
        tree = changed.get("sha")
        if not isinstance(tree, str) or len(tree) != 40 or not is_object_id(tree):
            raise Unproven
        run_id = source.branch.removeprefix("kora/review/")
        message = f"Kora review {source.repo} {run_id}\n"
        signature = "Kora <kora@example.invalid> 946684800 +0000"
        raw = (
            f"tree {tree}\nparent {source.base_commit}\n"
            f"author {signature}\ncommitter {signature}\n\n{message}"
        )
        if git_id("commit", raw.encode()) != source.commit:
            raise Unproven
        identity: JsonObject = {
            "name": "Kora",
            "email": "kora@example.invalid",
            "date": "2000-01-01T00:00:00Z",
        }
        commit = await self.post(
            "/git/commits",
            {
                "tree": tree,
                "message": message,
                "parents": [source.base_commit],
                "author": identity,
                "committer": identity,
            },
        )
        parents = commit.get("parents")
        if (
            tree_of(commit, source.commit) != tree
            or not isinstance(parents, list)
            or len(parents) != 1
            or not isinstance(parents[0], dict)
            or parents[0].get("sha") != source.base_commit
        ):
            raise Unproven
        await self.repository()
        await self.branches(exists=False)
        ref = await self.post(
            "/git/refs", {"ref": f"refs/heads/{source.branch}", "sha": source.commit}
        )
        check_ref(ref, source.branch, source.commit)
        await self.repository()
        await self.branches(exists=True)


@dataclass
class Attempt:
    intent: str
    may_create: bool = False


class Publisher:
    def __init__(
        self, settings: SimulationSettings | GitHubSettings, exchange: Exchange
    ) -> None:
        self.settings = settings
        target = settings.target
        simulated = isinstance(settings, SimulationSettings)
        if (target.mode == "simulation") != simulated:
            raise ValueError
        self.config = GitHubConfiguration(
            repo=settings.repo,
            binding=target.mode,
            binding_revision=1,
            repository_id=target.repository_id,
            owner=target.owner,
            repository=target.repository,
            base_branch=target.base_branch,
            provider_instance=target.mode,
            bot_account_id=target.bot_account_id,
            api_origin=f"https://127.0.0.1:{settings.port}"
            if simulated
            else API_ORIGIN,
            ca_file=settings.ca_file if simulated else None,
        )
        self.tls = self.config.tls()
        self.exchange = exchange
        self.app = App(settings) if isinstance(settings, GitHubSettings) else None
        self.repository = LocalCandidateRepository(
            repo=settings.repo,
            directory=Path(settings.directory),
            base_commit=settings.base_commit,
            path=settings.path,
            search_path=os.get_exec_path(),
        )
        self.attempts: dict[str, Attempt] = {}

    def session(self, token: str) -> AbstractAsyncContextManager[GitHubExchange]:
        return self.exchange(self.config.api_origin, self.tls, token)

    @asynccontextmanager
    async def connect(self, request: Request) -> AsyncGenerator[Remote]:
        if self.app is None:
            target = self.settings.target
            token = (
                f"simulation-{target.app_id}-{target.installation_id}-"
                f"{target.bot_account_id}"
            )
            login = None
        else:
            token, login = await self.app.mint(request.operation, self.session)
        async with self.session(token) as api:
            if login is not None:
                await check_access(api, self.config, login)
            yield Remote(api, self.config, request.source, login)

    async def dispatch(self, request: Request) -> bytes:
        source = request.source
        attempt = self.attempts.get(source.branch)
        if attempt is not None and attempt.intent != request.intent_sha256:
            return answer(request, "refused")
        if request.operation == "lookup":
            async with self.connect(request) as remote:
                return answer(request, "observed", await remote.lookup())
        creating = request.operation == "create"
        if creating and attempt is None:
            return answer(request, "refused")
        if attempt is not None and (not creating or not attempt.may_create):
            return answer(request, "unknown")
        if attempt is None and len(self.attempts) >= MAX_ATTEMPTS:
            return answer(request, "refused")
        replacement = await self.repository.read_verified(
            source.branch,
            source.commit,
            source.diff_sha256,
            source.replacement_sha256,
        )
        async with self.connect(request) as remote:
            await remote.repository()
            if await remote.history():
                return answer(request, "refused")
            await remote.branches(exists=creating)
            attempt = Attempt(request.intent_sha256)
            self.attempts[source.branch] = attempt
            if creating:
                return answer(request, "created", await remote.create())
            await remote.publish(replacement)
        attempt.may_create = True
        return answer(request, "published")

    async def process(self, data: bytearray) -> bytes:
        if (
            not data.startswith(b"{")
            or not data.endswith(b"}\n")
            or data.count(b"\n") != 1
            or b"\r" in data
        ):
            return b""
        value = decode_strict_json(data, LIMIT, 4)
        if not isinstance(value, dict):
            return b""
        try:
            request = Request.model_validate(value, strict=True)
        except ValidationError:
            return b""
        source = request.source
        if (
            request.target != self.settings.target
            or source.repo != self.settings.repo
            or source.base_commit != self.settings.base_commit
            or source.path != self.settings.path
        ):
            return answer(request, "refused")
        try:
            async with asyncio.timeout(24):
                return await self.dispatch(request)
        except LocalCandidateError:
            return answer(request, "refused")
        except (
            Unproven,
            GitHubTransportError,
            KoraProtocolError,
            OSError,
            ValidationError,
        ):
            return answer(request, "unknown")


async def handle(client: socket.socket, publisher: Publisher) -> None:
    loop = asyncio.get_running_loop()
    data = bytearray()
    async with asyncio.timeout(5):
        while chunk := await loop.sock_recv(client, LIMIT + 1 - len(data)):
            data.extend(chunk)
            if len(data) > LIMIT:
                remaining = LIMIT
                while remaining:
                    discarded = await loop.sock_recv(client, remaining)
                    if not discarded:
                        break
                    remaining -= len(discarded)
                return
    reply = await publisher.process(data)
    async with asyncio.timeout(5):
        await loop.sock_sendall(client, reply)


async def serve(path: Path, publisher: Publisher) -> None:
    if len(os.fsencode(path)) > 100 or not str(path).isprintable():
        raise ValueError
    source = peers.DarwinSource if sys.platform == "darwin" else peers.CredentialSource
    credentials = source(NativeIdentityReader())
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    if task is None:
        raise RuntimeError
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    with (
        closing(
            DirectoryAnchor.open_path(path.parent, stable_placement=True)
        ) as parent,
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
    ):
        listener.setblocking(False)
        listener.bind(str(path))
        bound = path.lstat()
        try:
            path.chmod(0o600)
            listener.listen(1)
            sys.stdout.write("ready\n")
            sys.stdout.flush()
            while True:
                client, _ = await loop.sock_accept(listener)
                with client:
                    client.setblocking(False)
                    try:
                        parent.verify()
                        peer = credentials.credentials(client)
                        peers.checked_peer(peer.uid, peer.pid)
                        await handle(client, publisher)
                    except (OSError, peers.PeerRefused, struct.error):
                        continue
        finally:
            if os.path.samestat(bound, path.lstat()):
                path.unlink()


def main(exchange: Exchange = github_exchange) -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--simulate", action="store_true")
    modes.add_argument("--github", action="store_true")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--socket", type=Path, required=True)
    args = parser.parse_args()
    try:
        with args.config.open("rb") as stream:
            raw = decode_strict_json(stream.read(LIMIT + 1), LIMIT, 4)
        model = GitHubSettings if args.github else SimulationSettings
        publisher = Publisher(model.model_validate(raw, strict=True), exchange)
        asyncio.run(serve(args.socket, publisher))
    except (OSError, ValueError, KoraProtocolError, FilesystemError):
        sys.stderr.write("Publisher configuration or socket unavailable.\n")
        return 1
    except (KeyboardInterrupt, asyncio.CancelledError):
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
