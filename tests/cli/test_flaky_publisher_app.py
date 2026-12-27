from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.standalone.repair_publisher import Publisher
from tests.cli.test_flaky_publisher import (
    SCRIPT,
    TARGET,
    Simulation,
    launch,
    prepare,
    rejected_start,
)
from tests.support.github_host import (
    API_RESOURCE,
    BOT_ID,
    BOT_LOGIN,
    NUMBER,
    OWNER,
    REPOSITORY_ID,
    WEB_RESOURCE,
    Reply,
    github_host,
    refused,
    response,
)
from tests.support.https_fixture import create_authority

LIVE = TARGET.model_copy(update={"mode": "github"})
CLIENT = "Iv1.fixture"
INSTALL = API_RESOURCE + "/installation"
MINT = f"/app/installations/{LIVE.installation_id}/access_tokens"
REPOSITORIES = "/installation/repositories?per_page=2"
USER = "/users/fixture-app%5Bbot%5D"
READ: JsonObject = {"metadata": "read", "pull_requests": "read"}
PUBLISH: JsonObject = {**READ, "contents": "write"}
CREATE: JsonObject = {**READ, "contents": "read", "pull_requests": "write"}
DRIVER = """
import runpy
import sys
import ssl
from kora.plugins.vcs.git.github_http import github_exchange

def guard(event, args):
    if event == "socket.getaddrinfo" and args[0] != "127.0.0.1":
        raise AssertionError(event)
    if event == "socket.connect" and args[1] != ("127.0.0.1", port):
        raise AssertionError(event)
    if event == "subprocess.Popen":
        for marker in ("PRIVATE KEY", "ghs_", "Iv1.fixture", "app.pem"):
            if marker in repr(args):
                raise AssertionError(event)

def loopback(origin, tls, token):
    assert origin == "https://api.github.com"
    assert tls.verify_mode == ssl.CERT_REQUIRED and tls.check_hostname
    return github_exchange(f"https://127.0.0.1:{port}", fixture, token)

port = int(sys.argv.pop(1))
fixture = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
fixture.load_verify_locations(sys.argv.pop(1))
sys.addaudithook(guard)
publisher = runpy.run_path(sys.argv.pop(1))
sys.exit(publisher["main"](loopback))
"""


def signing_key(path: Path) -> rsa.RSAPublicKey:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path.parent.mkdir(mode=0o700)
    with path.open("xb") as stream:
        path.chmod(0o600)
        stream.write(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    return key.public_key()


class AppHost(Simulation):
    def __init__(self, sim: Simulation, root: Path, public: rsa.RSAPublicKey) -> None:
        super().__init__(sim.published.root, sim.source, root / "home")
        self.public = public
        self.grants: list[JsonObject] = []
        self.calls: list[str] = []
        self.auth_fault = ""

    def draft(self) -> JsonObject:
        item = super().draft()
        item["html_url"] = f"{WEB_RESOURCE}/pull/{NUMBER}"
        if self.fault == "wrong_login":
            item["user"] = {"login": "other[bot]", "type": "Bot", "id": BOT_ID}
        if self.fault == "wrong_link":
            item["html_url"] = f"{WEB_RESOURCE}/pull/{NUMBER + 1}"
        return item

    def verify(self, value: str) -> None:
        assert value.startswith("Bearer ")
        claims = jwt.decode(
            value.removeprefix("Bearer "),
            self.public,
            algorithms=["RS256"],
            issuer=CLIENT,
            options={"require": ["iss", "iat", "exp"]},
        )
        assert 0 < claims["exp"] - claims["iat"] <= 600

    def get(self, path: str, authorization: str, origin: str) -> Reply:
        self.calls.append(path)
        fault = self.auth_fault
        if path == "/app":
            self.verify(authorization)
            if fault == "redirect":
                return refused(302)
            if fault == "malformed":
                return Reply(200, b'{"id":10,"id":10}')
            return response(
                200,
                {
                    "id": True if fault == "app" else LIVE.app_id,
                    "slug": "fixture-app",
                    "client_id": "other" if fault == "client" else CLIENT,
                },
            )
        if path == INSTALL:
            self.verify(authorization)
            return response(
                200,
                {
                    "id": 99 if fault == "installation" else LIVE.installation_id,
                    "app_id": 99 if fault == "foreign" else LIVE.app_id,
                    "app_slug": "fixture-app",
                    "client_id": "other" if fault == "install_client" else CLIENT,
                    "target_type": "Organization",
                    "suspended_at": "2025-01-01T00:00:00Z"
                    if fault == "suspended"
                    else None,
                    "account": {"login": "other" if fault == "owner" else OWNER},
                },
            )
        assert authorization == self.authorization
        if path == REPOSITORIES:
            links = ("</next>; rel=next",) if fault == "partial" else ()
            return response(
                200,
                {
                    "repositories": [
                        {"id": 1 if fault == "visible" else REPOSITORY_ID}
                    ],
                    "total_count": 2 if fault == "many" else 1,
                },
                links,
            )
        if path == USER:
            return response(
                200,
                {
                    "id": 1 if fault == "bot" else BOT_ID,
                    "type": "User" if fault == "human" else "Bot",
                    "login": "other[bot]" if fault == "login" else BOT_LOGIN,
                },
            )
        return super().get(path, authorization, origin)

    def post(self, path: str, authorization: str, payload: JsonObject) -> Reply | None:
        self.calls.append(path)
        if path != MINT:
            assert self.grants[-1]["permissions"] == (
                CREATE if path.endswith("/pulls") else PUBLISH
            )
            reply = super().post(path, authorization, payload)
            if path.endswith("/pulls") and self.fault == "malformed_created":
                return Reply(201, b'{"number":')
            if path.endswith("/git/refs") and self.fault == "conflict":
                return refused(422)
            return reply
        self.verify(authorization)
        self.grants.append(payload)
        fault = self.auth_fault
        if fault == "lost_token":
            return None
        if fault == "token_status":
            return refused(403)
        token = f"ghs_fixture_{len(self.grants)}"
        self.authorization = f"Bearer {token}"
        duration = {"expired": -10, "long": 4000, "short": 1}.get(fault, 3600)
        expires = datetime.now(UTC) + timedelta(seconds=duration)
        minted: JsonObject = {
            "token": "wrong" if fault == "token" else token,
            "permissions": {"admin": "write"}
            if fault == "permission"
            else payload["permissions"],
            "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "repository_selection": "all" if fault == "all" else "selected",
        }
        if fault == "scope":
            minted["repositories"] = [{"id": REPOSITORY_ID}, {"id": 2}]
        return response(201, minted)


def settings(sim: Simulation, path: Path) -> JsonObject:
    return {
        "target": LIVE.model_dump(mode="json"),
        "repo": sim.source.repo,
        "directory": str(sim.published.root),
        "base_commit": sim.base,
        "path": sim.source.path,
        "private_key_file": str(path),
        "client_id": CLIENT,
    }


@asynccontextmanager
async def running_app(
    root: Path, simulation: Simulation | None = None
) -> AsyncGenerator[tuple[AppHost, Publisher]]:
    sim = simulation or await prepare(root)
    pem = root / "private" / "app.pem"
    host = AppHost(sim, root, signing_key(pem))
    ca = create_authority(root)
    config = root / "app.json"
    config.write_bytes(canonical_bytes(settings(sim, pem)))
    with (
        github_host(host, root / "server.pem") as endpoint,
        TemporaryDirectory(dir=Path("/", "tmp").resolve()) as directory,
    ):
        async with launch(
            root,
            Path(directory) / "p.sock",
            config,
            LIVE,
            "-c",
            DRIVER,
            str(endpoint.server_port),
            str(ca.bundle),
            str(SCRIPT),
            "--github",
        ) as client:
            yield host, client


@pytest.mark.asyncio
async def test_scoped_app_grants_and_single_draft(tmp_path: Path) -> None:
    async with running_app(tmp_path) as (host, client):
        source = host.source

        published = await client.call("publish", source)
        created = await client.call("create", source)
        duplicate = await client.call("create", source)
        observed = await client.call("lookup", source)

        assert (published.status, published.account_id) == ("published", BOT_ID)
        assert (created.status, created.number, created.account_id) == (
            "created",
            NUMBER,
            BOT_ID,
        )
        assert duplicate.status == "unknown"
        assert (observed.status, observed.number, observed.account_id) == (
            "observed",
            NUMBER,
            BOT_ID,
        )
        assert host.grants == [
            {"permissions": rights, "repository_ids": [REPOSITORY_ID]}
            for rights in (PUBLISH, CREATE, READ)
        ]
        auth = ["/app", INSTALL, MINT, REPOSITORIES, USER]
        assert [path for path in host.calls if path in auth] == auth * 3
        assert [path for path, _ in host.writes] == [
            "/git/blobs",
            "/git/trees",
            "/git/commits",
            "/git/refs",
            "/pulls",
        ]
        assert host.writes[-1][1]["draft"] is True
        assert host.head == source.commit


@pytest.mark.asyncio
async def test_authentication_failures_never_reach_the_repository(
    tmp_path: Path,
) -> None:
    async with running_app(tmp_path) as (host, client):
        stages = {
            "/app": ["redirect", "malformed", "app", "client"],
            INSTALL: [
                "installation",
                "foreign",
                "suspended",
                "owner",
                "install_client",
            ],
            MINT: [
                "token_status",
                "lost_token",
                "expired",
                "long",
                "short",
                "token",
                "permission",
                "all",
                "scope",
            ],
            REPOSITORIES: ["many", "partial", "visible"],
            USER: ["bot", "human", "login"],
        }
        results: list[tuple[str, list[str]]] = []

        for faults in stages.values():
            for fault in faults:
                host.calls.clear()
                host.auth_fault = fault
                reply = await client.call("publish", host.source)
                results.append((reply.status, list(host.calls)))

        assert results == [
            ("unknown", list(stages)[:index])
            for index, faults in enumerate(stages.values(), 1)
            for _ in faults
        ]
        assert not host.reads
        assert not host.writes


@pytest.mark.asyncio
async def test_wrong_mode_and_existing_head_have_no_create_authority(
    tmp_path: Path,
) -> None:
    async with running_app(tmp_path) as (host, client):
        simulated = Publisher(client.path, TARGET)
        host.head = host.source.commit

        wrong = await simulated.call("publish", host.source)
        existing = await client.call("publish", host.source)
        unowned = await client.call("create", host.source)

        assert wrong.status == unowned.status == "refused"
        assert existing.status == "unknown"
        assert len(host.grants) == 1
        assert not host.writes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault", "observed"),
    [
        ("lost", True),
        ("malformed_created", True),
        ("wrong_login", False),
        ("wrong_link", False),
    ],
)
async def test_ambiguous_app_create_can_only_be_observed(
    tmp_path: Path, fault: str, observed: bool
) -> None:
    async with running_app(tmp_path) as (host, client):
        assert (await client.call("publish", host.source)).status == "published"
        host.fault = fault

        create = await client.call("create", host.source)
        retry = await client.call("create", host.source)
        lookup = await client.call("lookup", host.source)

        assert create.status == retry.status == "unknown"
        assert (lookup.status, lookup.number) == (
            ("observed", NUMBER) if observed else ("unknown", None)
        )
        assert len(host.grants) == 3
        assert sum(path == "/pulls" for path, _ in host.writes) == 1


@pytest.mark.asyncio
async def test_cli_pins_key_and_has_no_github_endpoint_overrides(
    tmp_path: Path,
) -> None:
    sim = await prepare(tmp_path)
    key = tmp_path / "private" / "app.pem"
    signing_key(key)
    raw = settings(sim, key)
    config = tmp_path / "app.json"
    linked = key.with_suffix(".link")
    linked.symlink_to(key)
    exposed = key.with_suffix(".public")
    exposed.write_bytes(key.read_bytes())
    exposed.chmod(0o644)
    malformed = key.with_suffix(".invalid")
    malformed.write_bytes(b"invalid key")
    malformed.chmod(0o600)
    oversized = key.with_suffix(".large")
    oversized.write_bytes(b"a" * 16385)
    oversized.chmod(0o600)
    inside = sim.published.root / "private" / "app.pem"
    signing_key(inside)
    directory = key.parent / "other"
    shared = directory / "app.pem"
    signing_key(shared)
    directory.chmod(0o755)
    invalid: list[JsonObject] = [
        {"target": TARGET.model_dump(mode="json")},
        {"api_origin": "https://example.invalid"},
        {"ca_file": str(create_authority(tmp_path).bundle)},
        {"port": 443},
        {"token": "unused"},
        *(
            {"private_key_file": str(path)}
            for path in (
                linked,
                exposed,
                malformed,
                oversized,
                inside,
                shared,
                Path("private/app.pem"),
            )
        ),
    ]

    results: list[int] = []
    with TemporaryDirectory(dir=Path("/", "tmp").resolve()) as directory_name:
        socket = Path(directory_name) / "p.sock"
        for overrides in invalid:
            config.write_bytes(canonical_bytes({**raw, **overrides}))
            results.append(await rejected_start(tmp_path, config, socket, "--github"))

    assert results == [1] * len(invalid)


@pytest.mark.asyncio
async def test_ref_conflict_never_authorizes_a_matching_head(tmp_path: Path) -> None:
    async with running_app(tmp_path) as (host, client):
        host.fault = "conflict"

        result = await client.call("publish", host.source)
        create = await client.call("create", host.source)

        assert result.status == create.status == "unknown"
        assert host.head == host.source.commit
        assert len(host.grants) == 1
        assert not host.records
