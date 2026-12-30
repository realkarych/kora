import asyncio
import base64
import hmac
import json
import ssl
import subprocess
import sys
from collections.abc import AsyncIterator, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
from pathlib import Path
from runpy import run_path
from typing import Protocol

import httpx
import jwt
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from kora.api.webhook_auth import SignedDelivery
from kora.conformance.capture import Capture
from kora.ir.json import JsonObject, JsonValue, parse_json_object
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.runs import AcceptedRun
from kora.plugins.vcs.git import github_http
from kora.protocols.errors import KoraProtocolError
from kora.protocols.time import Clock, SystemClock
from kora.standalone.local_repair import repair_key
from kora.standalone.webhook_keys import webhook_keys
from tests.api.support import api_capture
from tests.cli.test_checkout_label import (
    AUDITED,
    BASE,
    DELIVERY,
    DIGEST,
    INTAKE,
    RELABEL,
    VERSION,
)
from tests.cli.test_flaky_test_example import check
from tests.plugins.secrets.file_support import private_directory, write_secret
from tests.support.github_app_host import WireRequest, write_reply
from tests.support.github_host import response
from tests.support.https_fixture import create_authority

__all__ = ["api_capture"]

SCRIPT = INTAKE / "github_label.py"
BINDING = "01J00000000000000000000001"
GITHUB = b"synthetic-label-delivery-fixture-key"
TEAM = b"synthetic-checkout-issue-signing-key"
PERMISSIONS: JsonObject = {"actions": "read", "issues": "read", "metadata": "read"}
LABEL: JsonObject = {
    "binding_id": BINDING,
    "owner_id": "01J00000000000000000000002",
    "repository_id": 31,
    "issue_id": 51,
    "issue_number": 17,
    "sender_id": 41,
    "run_id": 61,
    "attempt": 2,
}
REPO = "/repos/fixture/checkout"
INSTALL = "/app/installations/21"
MINT = INSTALL + "/access_tokens"
VISIBLE = "/installation/repositories?per_page=2"
RUN = REPO + "/actions/runs/61"
JOBS = RUN + "/attempts/2/jobs?per_page=100"
ISSUE = REPO + "/issues/17"
PERMISSION = REPO + "/collaborators/engineer/permission"
HOOK = "/api/v1/hooks/default/review_checkout_repair/checkout_issue"
RECEIPT: JsonObject = {
    "outcome": "accepted",
    "status": "pending",
    "run_id": "run_01J00000000000000000000003",
    "graph_version_id": VERSION,
}


class Adapter(Protocol):
    async def __call__(
        self,
        directory: Path,
        raw: bytes,
        env: Mapping[str, str],
        *,
        transport: httpx.ASGITransport | None = None,
        delivery_clock: Clock = ...,
    ) -> AcceptedRun: ...


def event(**changes: object) -> bytes:
    return json.dumps(
        {
            **json.loads((INTAKE / "github.json").read_bytes()),
            "repository": {"id": 31, "full_name": "fixture/checkout"},
            "sender": {"id": 41, "login": "engineer", "type": "User"},
            "label": {"id": 19, "name": "kora-fix"},
            **changes,
        }
    ).encode()


def environment(raw: bytes) -> dict[str, str]:
    return {
        "HTTP_X_GITHUB_EVENT": "issues",
        "HTTP_X_GITHUB_DELIVERY": DELIVERY,
        "HTTP_X_HUB_SIGNATURE_256": "sha256="
        + hmac.digest(GITHUB, raw, "sha256").hex(),
        "KORA_TEAM_REPAIR_LABEL": json.dumps(LABEL),
        "KORA_TEAM_REPAIR": json.dumps(
            {
                "graph_version": VERSION,
                "repo": "checkout",
                "path": "tests/test_checkout.py",
                "check_socket": "/private/check.sock",
                "base_commit": BASE,
                "check_sha256": DIGEST,
            }
        ),
    }


def replies(
    *,
    owner: str = "fixture",
    repository: str = "checkout",
    repo_id: int = 31,
    base: str = BASE,
    job: str = "e2e-checkout",
    issue_id: int = 51,
    issue_number: int = 17,
    run_id: int = 61,
) -> dict[str, JsonObject]:
    repo: JsonObject = {"id": repo_id, "full_name": f"{owner}/{repository}"}
    path = f"/repos/{owner}/{repository}"
    run = path + f"/actions/runs/{run_id}"
    failed: JsonObject = {
        "head_sha": base,
        "run_attempt": 2,
        "status": "completed",
        "conclusion": "failure",
    }
    return {
        "/app": {"id": 11, "client_id": "fixture-app", "permissions": PERMISSIONS},
        INSTALL: {
            "id": 21,
            "app_id": 11,
            "permissions": PERMISSIONS,
            "repository_selection": "selected",
            "suspended_at": None,
            "account": {"login": owner},
            "target_type": "Organization",
        },
        MINT: {
            "token": "ghs_synthetic",
            "permissions": PERMISSIONS,
            "expires_at": (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
        },
        VISIBLE: {"total_count": 1, "repositories": [repo]},
        path: dict(repo),
        run: {**failed, "id": run_id, "repository": repo, "head_repository": repo},
        run + "/attempts/2/jobs?per_page=100": {
            "total_count": 1,
            "jobs": [{**failed, "run_id": run_id, "name": job, "log": "untrusted"}],
        },
        path + f"/issues/{issue_number}": {
            "id": issue_id,
            "number": issue_number,
            "state": "open",
            "body": "untrusted",
            "labels": [{"id": 19, "name": "kora-fix"}],
        },
        path + "/collaborators/engineer/permission": {
            "permission": "write",
            "user": {"id": 41, "login": "engineer", "type": "User"},
        },
        HOOK: dict(RECEIPT),
    }


@dataclass
class Fixture:
    directory: Path
    port: int
    handle: Adapter
    data: dict[str, JsonObject]
    calls: list[WireRequest]
    app: rsa.RSAPublicKey


@pytest.fixture(scope="module")
def key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest_asyncio.fixture
async def peer(tmp_path: Path, key: rsa.RSAPrivateKey) -> AsyncIterator[Fixture]:
    authority = create_authority(tmp_path)
    directory = private_directory(tmp_path).resolve()
    write_secret(directory, "GITHUB_WEBHOOK", GITHUB)
    write_secret(directory, "WEBHOOK_" + BINDING, b"whsec_" + base64.b64encode(TEAM))
    write_secret(directory, "TEAM_CA", authority.bundle.read_bytes())
    write_secret(
        directory,
        "GITHUB_KEY",
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    data = replies()
    calls: list[WireRequest] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            call = await WireRequest.read(reader)
            calls.append(call)
            status = 201 if call.path in (MINT, HOOK) else 200
            await write_reply(writer, response(status, data[call.path]), False)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionResetError:
                pass

    exchange = github_http.github_exchange

    def local(
        origin: str, tls: ssl.SSLContext, token: str
    ) -> AbstractAsyncContextManager[github_http.GitHubExchange]:
        assert origin == "https://api.github.com"
        assert tls.check_hostname
        assert tls.verify_mode == ssl.CERT_REQUIRED
        local_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        local_tls.load_verify_locations(authority.bundle)
        return exchange(f"https://127.0.0.1:{port}", local_tls, token)

    handle: Adapter = partial(run_path(str(SCRIPT))["handle"], exchange=local)
    async with asyncio.TaskGroup() as tasks:

        def connected(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            tasks.create_task(serve(reader, writer))

        async with await asyncio.start_server(
            connected, "127.0.0.1", 0, ssl=authority.context
        ) as server:
            port = server.sockets[0].getsockname()[1]
            settings: JsonObject = {
                "owner": "fixture",
                "repository": "checkout",
                "app_id": 11,
                "client_id": "fixture-app",
                "installation_id": 21,
                "port": port,
            }
            write_secret(directory, "settings.json", canonical_bytes(settings))
            yield Fixture(directory, port, handle, data, calls, key.public_key())


@pytest.mark.asyncio
async def test_only_the_single_repo_read_token_and_local_parameters_are_used(
    peer: Fixture,
    tmp_path: Path,
) -> None:
    raw = event()
    home = tmp_path / "check"
    home.mkdir()
    code, expected = check(home, b"", "--params")
    jobs = peer.data[JOBS]["jobs"]
    assert isinstance(jobs, list)
    assert isinstance(jobs[0], dict)
    del jobs[0]["run_attempt"]

    result = await peer.handle(peer.directory, raw, environment(raw))

    assert result == AcceptedRun.model_validate(RECEIPT)
    assert code == 0
    assert [call.path for call in peer.calls] == list(peer.data)
    assert [call.path for call in peer.calls if call.method == "POST"] == [MINT, HOOK]
    for call in peer.calls[:3]:
        claims = jwt.decode(
            call.authorization.removeprefix("Bearer "), peer.app, algorithms=["RS256"]
        )
        assert claims["iss"] == "fixture-app"
    assert peer.calls[2].payload == {"repository_ids": [31], "permissions": PERMISSIONS}
    assert all(
        call.authorization == "Bearer ghs_synthetic" for call in peer.calls[3:-1]
    )
    assert peer.calls[-1].authorization == "None"
    assert peer.calls[-1].payload == expected


@pytest.mark.asyncio
async def test_signed_relabel_and_replay_use_one_delivery(
    peer: Fixture, api_capture: Capture
) -> None:
    raw = event()
    changed = event(log="untrusted", graph_version="latest")
    key = repair_key(VERSION, "checkout", BASE, "tests/test_checkout.py", DIGEST)
    expected = (
        "repair-" + sha256(canonical_bytes({"repair": key, "label": LABEL})).hexdigest()
    )
    requests: list[Request] = []
    timeouts: list[object] = []
    keys = webhook_keys(peer.directory)
    assert keys is not None

    class DeliveryTransport(httpx.ASGITransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            timeouts.append(request.extensions["timeout"])
            return await super().handle_async_request(request)

    async def receive(request: Request) -> JSONResponse:
        await SignedDelivery.parse(request).verify(
            SystemClock(), BINDING, await request.body(), keys, api_capture.diagnostics
        )
        requests.append(request)
        return JSONResponse(RECEIPT, status_code=201 if len(requests) == 1 else 200)

    transport = DeliveryTransport(
        app=Starlette(routes=[Route(HOOK, receive, methods=["POST"])])
    )

    first = await peer.handle(
        peer.directory, raw, environment(raw), transport=transport
    )
    replay = await peer.handle(
        peer.directory, raw, environment(raw), transport=transport
    )
    relabel = await peer.handle(
        peer.directory,
        changed,
        environment(changed) | {"HTTP_X_GITHUB_DELIVERY": RELABEL},
        transport=transport,
    )

    assert first == replay == relabel
    assert timeouts == [httpx.Timeout(25.0).as_dict()] * 3
    assert len(requests) == 3
    assert len(peer.calls) == 3 * (len(peer.data) - 1)
    for request in requests:
        assert request.headers["webhook-id"] == expected
        assert str(request.url) == f"https://127.0.0.1:{peer.port}{HOOK}"
        body = await request.body()
        assert body == await requests[0].body()
        assert b"untrusted" not in body
        assert "authorization" not in request.headers
        assert "cookie" not in request.headers


@pytest.mark.asyncio
async def test_ingress_rejects_before_minting(peer: Fixture) -> None:
    raw = event()
    env = environment(raw)
    bad_events = [
        raw.replace(b'"action":', b'"action":"labeled","action":'),
        b" " * (256 * 1024) + raw,
        event(action="unlabeled"),
        event(installation={"id": 22}),
        event(repository={"id": 32, "full_name": "fixture/checkout"}),
        event(repository={"id": 31, "full_name": "fixture/other"}),
        event(sender={"id": 41, "login": "engineer", "type": "Bot"}),
        event(sender={"id": 42, "login": "engineer", "type": "User"}),
        event(sender={"id": 41, "login": "../escape", "type": "User"}),
        event(issue={"id": 51, "number": 18, "state": "open"}),
        event(issue={"id": 51, "number": 17, "state": "open", "pull_request": None}),
        event(label={"id": 19, "name": "kora-fix "}),
    ]
    invalid_headers = [
        {"HTTP_X_GITHUB_EVENT": "pull_request"},
        {"HTTP_X_GITHUB_DELIVERY": "invalid"},
        {"HTTP_X_HUB_SIGNATURE_256": env["HTTP_X_HUB_SIGNATURE_256"].upper()},
        {"HTTP_X_HUB_SIGNATURE_256": ""},
        {
            "HTTP_X_HUB_SIGNATURE_256": environment(raw + b" ")[
                "HTTP_X_HUB_SIGNATURE_256"
            ]
        },
    ]
    invalid_pins = [
        {"sender_id": True},
        {"attempt": 0},
        {"owner_id": "user"},
        {"binding_id": "binding"},
        {"extra": "field"},
    ]

    for body in bad_events:
        with pytest.raises(ValueError, match="delivery_refused"):
            await peer.handle(peer.directory, body, environment(body))
    for changes in invalid_headers:
        with pytest.raises(ValueError, match="delivery_refused"):
            await peer.handle(peer.directory, raw, env | changes)
    for changes in invalid_pins:
        with pytest.raises(ValidationError):
            await peer.handle(
                peer.directory,
                raw,
                env | {"KORA_TEAM_REPAIR_LABEL": json.dumps(LABEL | changes)},
            )

    assert not peer.calls


@pytest.mark.asyncio
async def test_stdin_failure_is_content_free_and_offline(peer: Fixture) -> None:
    raw = event()
    env = environment(raw) | {"HOME": str(peer.directory), "PATH": ""}

    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", AUDITED, SCRIPT, peer.directory],
        cwd=peer.directory,
        input=raw + b" ",
        env=env,
        check=False,
        capture_output=True,
        timeout=15,
    )

    assert result.returncode == 1
    assert result.stdout == b""
    assert result.stderr == b"Cannot confirm the checkout repair delivery.\n"
    assert not peer.calls


@pytest.mark.asyncio
async def test_reject_unprotected_keys_and_configurable_origins(peer: Fixture) -> None:
    raw = event()
    pem = peer.directory / "GITHUB_KEY"
    config = peer.directory / "settings.json"
    settings = json.loads(config.read_bytes())

    pem.chmod(0o644)
    with pytest.raises(ValueError, match="delivery_refused"):
        await peer.handle(peer.directory, raw, environment(raw))
    pem.chmod(0o600)
    for key in ("api_origin", "team_url"):
        config.write_text(json.dumps(settings | {key: "https://example.invalid"}))
        with pytest.raises(ValidationError, match="Extra inputs"):
            await peer.handle(peer.directory, raw, environment(raw))

    assert not peer.calls


@pytest.mark.asyncio
async def test_wrong_private_ca_prevents_team_delivery(
    peer: Fixture, tmp_path: Path
) -> None:
    raw = event()
    other = tmp_path / "other"
    other.mkdir()
    (peer.directory / "TEAM_CA").write_bytes(
        create_authority(other).bundle.read_bytes()
    )

    with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
        await peer.handle(peer.directory, raw, environment(raw))

    assert [call.path for call in peer.calls] == list(peer.data)[:-1]


@pytest.mark.parametrize(
    ("path", "change"),
    [
        ("/app", {"id": 12}),
        ("/app", {"permissions": {**PERMISSIONS, "contents": "write"}}),
        (INSTALL, {"repository_selection": "all"}),
        (INSTALL, {"app_id": 12}),
        (INSTALL, {"suspended_at": "2026-01-01T00:00:00Z"}),
        (MINT, {"permissions": {**PERMISSIONS, "issues": "write"}}),
        (MINT, {"repositories": [{"id": 32}]}),
        (MINT, {"expires_at": "2000-01-01T00:00:00Z"}),
        (VISIBLE, {"total_count": True}),
        (VISIBLE, {"repositories": [{"id": 31}, {"id": 32}]}),
        (REPO, {"id": 32}),
        (RUN, {"id": 62}),
        (RUN, {"run_attempt": 3}),
        (RUN, {"head_sha": "a" * 40}),
        (RUN, {"head_repository": {"id": 32, "full_name": "fixture/checkout"}}),
        (RUN, {"conclusion": "success"}),
        (JOBS, {"total_count": 2}),
        (ISSUE, {"id": 52}),
        (ISSUE, {"state": "closed"}),
        (ISSUE, {"pull_request": {}}),
        (ISSUE, {"labels": [{"id": 20, "name": "kora-fix"}]}),
        (PERMISSION, {"permission": "read", "role_name": "write"}),
        (PERMISSION, {"user": {"type": "User", "id": 42, "login": "engineer"}}),
        (
            PERMISSION,
            {
                "user": {
                    "type": "User",
                    "id": 41,
                    "login": "engineer",
                    "permissions": {"push": False},
                }
            },
        ),
    ],
)
@pytest.mark.asyncio
async def test_missing_current_evidence_stops_at_the_failed_check(
    peer: Fixture, path: str, change: JsonObject
) -> None:
    raw = event()
    peer.data[path].update(change)

    with pytest.raises((ValueError, KoraProtocolError)):
        await peer.handle(peer.directory, raw, environment(raw))

    assert [call.path for call in peer.calls] == list(peer.data)[
        : list(peer.data).index(path) + 1
    ]


@pytest.mark.asyncio
async def test_job_must_be_unique_and_match_the_pinned_failure(peer: Fixture) -> None:
    raw = event()
    jobs = peer.data[JOBS]["jobs"]
    assert isinstance(jobs, list)
    job = jobs[0]
    assert isinstance(job, dict)
    invalid: list[list[JsonValue]] = [
        [job, job],
        [job | {"name": "build"}],
        [job | {"conclusion": "success"}],
        [job | {"run_id": 62}],
        [job | {"run_attempt": 1}],
        [job | {"head_sha": "a" * 40}],
    ]

    for items in invalid:
        peer.data[JOBS] = {"total_count": len(items), "jobs": items}
        with pytest.raises(ValueError, match="delivery_refused"):
            await peer.handle(peer.directory, raw, environment(raw))

    assert HOOK not in [call.path for call in peer.calls]


@pytest.mark.parametrize("status", [200, 201, 307, 403])
@pytest.mark.asyncio
async def test_no_redirect_or_retry_and_only_pinned_receipts(
    peer: Fixture, status: int
) -> None:
    raw = event()
    requests: list[Request] = []

    async def answer(request: Request) -> JSONResponse:
        requests.append(request)
        return JSONResponse(
            {**RECEIPT, "graph_version_id": "gv_" + BINDING}
            if status in (200, 201)
            else RECEIPT,
            status_code=status,
            headers={"Location": "https://example.invalid" + HOOK},
        )

    transport = httpx.ASGITransport(
        app=Starlette(routes=[Route(HOOK, answer, methods=["POST"])])
    )

    with pytest.raises(ValueError, match="delivery_refused"):
        await peer.handle(peer.directory, raw, environment(raw), transport=transport)

    assert len(requests) == 1
    assert requests[0].url.path == HOOK


PRODUCT: JsonObject = {
    "namespace": "finance",
    "graph": "repair_invoice_terms",
    "trigger_name": "billing_policy",
    "job": "invoice-policy",
    "params": {"required_days": 30, "private": "local input"},
}


def product_repair(raw: bytes) -> JsonObject:
    pins = {"repo": "billing", "path": "policies/invoice.json", "check_sha256": DIGEST}
    return {
        **parse_json_object(json.loads(environment(raw)["KORA_TEAM_REPAIR"])),
        **pins,
        "intake": {
            "kind": "product",
            "binding_id": BINDING,
            "repository_id": 31,
            **pins,
        },
    }


@pytest.mark.asyncio
async def test_product_pins_are_required_before_minting(peer: Fixture) -> None:
    raw = event()
    env = environment(raw)
    settings = peer.directory / "settings.json"
    config = parse_json_object(json.loads(settings.read_bytes()))
    repair = product_repair(raw)
    intake = repair["intake"]
    assert isinstance(intake, dict)
    invalid = [
        {**repair, "intake": intake | change}
        for change in (
            {"kind": "graph_improvement"},
            {"binding_id": VERSION[3:]},
            {"repository_id": 32},
            {"repo": "checkout"},
            {"path": "tests/test_checkout.py"},
            {"check_sha256": "a" * 64},
            {"job": "other"},
        )
    ]
    for key, value in (("repo", "../billing"), ("path", "../invoice.json")):
        invalid.append({**repair, key: value, "intake": {**intake, key: value}})
    invalid.extend(
        [
            {**repair, "intake": None},
            {**repair, "base_commit": "a" * 64},
            {**repair, "base_commit": "0" * 40},
            {**repair, "check_socket": "relative"},
            {k: v for k, v in repair.items() if k != "intake"},
        ]
    )
    product_env = env | {"KORA_TEAM_REPAIR": json.dumps(repair)}

    with pytest.raises(ValueError, match="delivery_refused"):
        await peer.handle(peer.directory, raw, product_env)
    settings.write_bytes(canonical_bytes({**config, "product": PRODUCT}))
    with pytest.raises(ValueError, match="delivery_refused"):
        await peer.handle(peer.directory, raw, env)
    for pin in invalid:
        with pytest.raises(
            ValueError, match="invalid repair settings|invalid_configuration|intake"
        ):
            await peer.handle(
                peer.directory, raw, env | {"KORA_TEAM_REPAIR": json.dumps(pin)}
            )
    bad_inputs: list[JsonObject] = [
        {"graph": "../other"},
        {"namespace": "a/b"},
        {"trigger_name": "hook?"},
        {"url": "https://example.invalid"},
        {"job": "  "},
        {"params": []},
    ]
    for change in bad_inputs:
        settings.write_bytes(
            canonical_bytes({**config, "product": {**PRODUCT, **change}})
        )
        with pytest.raises(ValueError, match="delivery_refused|product"):
            await peer.handle(peer.directory, raw, product_env)

    valid = canonical_bytes({**config, "product": PRODUCT})
    for token, error in (
        (b'30,"required_days":60', "duplicate JSON member"),
        (b"9007199254740993.0", "integer precision"),
    ):
        settings.write_bytes(
            valid.replace(b'"required_days":30', b'"required_days":' + token)
        )
        with pytest.raises(ValueError, match=error):
            await peer.handle(peer.directory, raw, product_env)

    assert not peer.calls


@pytest.mark.asyncio
async def test_product_job_and_inputs_come_only_from_private_settings(
    peer: Fixture,
) -> None:
    raw = event(job="e2e-checkout", params={"required_days": 90})
    settings = peer.directory / "settings.json"
    config = parse_json_object(json.loads(settings.read_bytes()))
    settings.write_bytes(canonical_bytes({**config, "product": PRODUCT}))
    env = environment(raw) | {"KORA_TEAM_REPAIR": json.dumps(product_repair(raw))}
    target = "/api/v1/hooks/finance/repair_invoice_terms/billing_policy"
    received: list[bytes] = []

    async def accept(request: Request) -> JSONResponse:
        received.append(await request.body())
        return JSONResponse(RECEIPT, status_code=201)

    transport = httpx.ASGITransport(
        app=Starlette(routes=[Route(target, accept, methods=["POST"])])
    )

    with pytest.raises(ValueError, match="delivery_refused"):
        await peer.handle(peer.directory, raw, env, transport=transport)
    peer.data[JOBS] = replies(job="invoice-policy")[JOBS]
    result = await peer.handle(peer.directory, raw, env, transport=transport)

    assert result == AcceptedRun.model_validate(RECEIPT)
    assert [json.loads(body) for body in received] == [PRODUCT["params"]]
    assert all(
        b"local input" not in canonical_bytes(call.payload)
        for call in peer.calls
        if call.payload is not None
    )


@pytest.mark.asyncio
async def test_product_usage_and_refusal_are_content_free_and_offline(
    peer: Fixture,
) -> None:
    raw = event()
    settings = peer.directory / "settings.json"
    config = parse_json_object(json.loads(settings.read_bytes()))
    settings.write_bytes(canonical_bytes({**config, "product": PRODUCT}))
    env = environment(raw) | {
        "KORA_TEAM_REPAIR": json.dumps(product_repair(raw)),
        "HOME": str(peer.directory),
        "PATH": "",
    }

    def invoke(*args: Path) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [sys.executable, "-I", "-B", "-c", AUDITED, SCRIPT, *args],
            cwd=peer.directory,
            input=raw + b" ",
            env=env,
            check=False,
            capture_output=True,
            timeout=15,
        )

    usage = invoke()
    refused = invoke(peer.directory)

    assert usage.returncode == refused.returncode == 1
    assert usage.stdout == refused.stdout == b""
    assert usage.stderr == b"Usage: github_label.py PRIVATE_DIRECTORY\n"
    assert refused.stderr == b"Cannot confirm the repair delivery.\n"
    assert not peer.calls
