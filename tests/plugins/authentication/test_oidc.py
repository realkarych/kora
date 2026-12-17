import asyncio
import base64
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from hashlib import sha256
from unittest.mock import create_autospec
from urllib.parse import parse_qsl, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.rsa import (
    RSAPrivateKey,
    generate_private_key,
)
from httpx import AsyncByteStream, AsyncClient, ConnectError, Request, Response

from kora.plugins.authentication.oidc import (
    CAPACITY,
    LOGIN_LIFETIME,
    OidcSignIn,
    OidcUnavailable,
)
from kora.plugins.authentication.oidc_identity import (
    RESPONSE_LIMIT,
    OidcClient,
    OidcIdentity,
    OidcRejected,
    verify_token_response,
)
from tests.plugins.authentication.support import AuthorityClock

ISSUER = "https://id.example.test/tenant"
AUDIENCE = "kora-test"
SUBJECT = "User-X"
NOW = int(AuthorityClock().now().timestamp())


class TokenStream(AsyncByteStream):
    def __init__(self, body: bytes, *, pause: bool = False) -> None:
        self.body = body
        self.entered = asyncio.Event()
        self.pause = pause
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.entered.set()
        if self.pause:
            await asyncio.Future[None]()
        yield self.body

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture(scope="module")
def signer() -> RSAPrivateKey:
    return generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def client(signer: RSAPrivateKey) -> OidcClient:
    return OidcClient(
        ISSUER,
        AUDIENCE,
        ISSUER + "/authorize",
        ISSUER + "/token",
        "https://kora.example.test/callback",
        signer.public_key(),
    )


def issued(
    signer: RSAPrivateKey,
    nonce: str,
    changes: dict[str, object] | None = None,
) -> dict[str, str]:
    claims: dict[str, object] = {
        "iss": ISSUER,
        "sub": SUBJECT,
        "aud": AUDIENCE,
        "nonce": nonce,
        "iat": NOW,
        "exp": NOW + 60,
        "email": "unrelated@example.test",
        "roles": ["admin"],
    }
    return {
        "token_type": "Bearer",
        "access_token": "local-test-access",
        "id_token": jwt.encode(claims | (changes or {}), signer, algorithm="RS256"),
    }


def test_identity_preserves_exact_subject_and_issuer() -> None:
    issuer = "https://id.example.test/"
    subject = "X" * 255

    identity = OidcIdentity(issuer, subject)

    assert identity.issuer == issuer
    assert identity.subject == subject
    assert identity != OidcIdentity(issuer, subject.lower())
    assert identity != OidcIdentity(issuer[:-1], subject)
    assert issuer not in repr(identity)
    assert subject not in repr(identity)


@pytest.mark.parametrize("subject", ["", "a" * 256, "bad\x00", "é", "\ud800"])
def test_subject_is_a_bounded_ascii_identifier(subject: str) -> None:
    with pytest.raises(OidcRejected):
        OidcIdentity(ISSUER, subject)


@pytest.mark.parametrize(
    "url",
    [
        "http://id.example.test",
        "https://user@id.example.test",
        "https://id.example.test?query",
        "https://id.example.test#fragment",
        "https://id.example.test:90000",
        "https://999.1.1.1/token",
        "https://id.example.test/café",
        "https://id.example.test/\n",
        "https://",
        ISSUER + "/" + "é" * 1024,
    ],
)
def test_endpoint_configuration_requires_bounded_https(
    client: OidcClient, url: str
) -> None:
    with pytest.raises(OidcRejected):
        replace(client, issuer=url)
    with pytest.raises(OidcRejected):
        replace(client, token_endpoint=url)


@pytest.mark.parametrize(
    "changes",
    [
        {"iss": ISSUER + "/"},
        {"iss": ISSUER.lower().replace("tenant", "Tenant")},
        {"sub": ""},
        {"sub": "Ж"},
        {"sub": None},
        {"azp": "different"},
        {"aud": "different"},
        {"aud": [AUDIENCE, "another"]},
        {"nonce": "other"},
        {"nonce": 1},
        {"iat": NOW + 1},
        {"nbf": NOW + 1},
        {"exp": NOW},
        {"exp": "9999999999"},
        {"iat": True},
        {"at_hash": "different"},
    ],
)
def test_signed_claims_must_match_this_login(
    signer: RSAPrivateKey, client: OidcClient, changes: dict[str, object]
) -> None:
    body = json.dumps(issued(signer, "login", changes)).encode()

    with pytest.raises(OidcRejected) as rejected:
        verify_token_response(client, body, "login", NOW)

    assert rejected.value.__context__ is None
    assert rejected.value.__cause__ is None
    assert SUBJECT not in str(rejected.value)


def test_signed_token_must_use_configured_key(client: OidcClient) -> None:
    other = generate_private_key(public_exponent=65537, key_size=2048)
    body = json.dumps(issued(other, "login")).encode()

    with pytest.raises(OidcRejected) as rejected:
        verify_token_response(client, body, "login", NOW)

    assert rejected.value.__context__ is None


@pytest.mark.asyncio
async def test_code_exchange_is_bound_to_the_browser_and_consumed_once(
    signer: RSAPrivateKey, client: OidcClient
) -> None:
    flow = OidcSignIn(client, AuthorityClock())
    redirect = flow.begin()
    query = dict(parse_qsl(urlsplit(redirect.location).query))
    state = query["state"]
    transport = create_autospec(AsyncClient, instance=True)
    response = Response(200, json=issued(signer, query["nonce"]))
    transport.send.return_value = response
    binding = redirect.browser_binding

    with pytest.raises(OidcRejected):
        await flow.finish(
            transport,
            state=state,
            browser_binding=flow.begin().browser_binding,
            code="example",
        )
    identity = await flow.finish(
        transport, state=state, browser_binding=binding, code="example"
    )
    with pytest.raises(OidcRejected):
        await flow.finish(
            transport, state=state, browser_binding=binding, code="example"
        )

    assert identity == OidcIdentity(ISSUER, SUBJECT)
    assert redirect.location.startswith(client.authorization_endpoint + "?")
    assert binding not in redirect.location
    assert state not in repr(redirect)
    assert query["scope"] == "openid"
    assert query["response_type"] == "code"
    assert query["code_challenge_method"] == "S256"
    transport.send.assert_awaited_once()
    request: Request = transport.send.await_args.args[0]
    form = dict(parse_qsl(request.content.decode("ascii")))
    verifier = form.pop("code_verifier")
    digest = sha256(verifier.encode("ascii")).digest()
    assert (
        query["code_challenge"]
        == base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    )
    assert verifier not in redirect.location
    assert request.method == "POST"
    assert str(request.url) == client.token_endpoint
    assert form == {
        "client_id": AUDIENCE,
        "redirect_uri": client.redirect_uri,
        "code": "example",
        "grant_type": "authorization_code",
    }
    assert transport.send.await_args.kwargs == {
        "auth": None,
        "stream": True,
        "follow_redirects": False,
    }
    assert response.is_closed


@pytest.mark.asyncio
async def test_pending_logins_are_bounded_and_expire(client: OidcClient) -> None:
    clock = AuthorityClock()
    flow = OidcSignIn(client, clock)
    pending = [flow.begin() for _ in range(CAPACITY)]
    first = pending[0]
    state = dict(parse_qsl(urlsplit(first.location).query))["state"]
    transport = create_autospec(AsyncClient, instance=True)

    with pytest.raises(OidcUnavailable):
        flow.begin()
    clock.moment += LOGIN_LIFETIME
    with pytest.raises(OidcRejected):
        await flow.finish(
            transport,
            state=state,
            browser_binding=first.browser_binding,
            code="example",
        )
    renewed = [flow.begin() for _ in range(CAPACITY)]
    flow.close()

    assert len(renewed) == CAPACITY
    transport.send.assert_not_awaited()
    with pytest.raises(OidcUnavailable):
        flow.begin()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["redirect", "oversized", "malformed", "busy", "network"]
)
async def test_exchange_failure_consumes_the_login_and_hides_response(
    client: OidcClient, failure: str
) -> None:
    flow = OidcSignIn(client, AuthorityClock())
    redirect = flow.begin()
    request = {
        "state": dict(parse_qsl(urlsplit(redirect.location).query))["state"],
        "browser_binding": redirect.browser_binding,
        "code": "private-code",
    }
    transport = create_autospec(AsyncClient, instance=True)
    status = {"redirect": 302, "busy": 503}.get(failure, 200)
    body = (
        b"x" * (RESPONSE_LIMIT + 1) if failure == "oversized" else b"private-response"
    )
    stream = TokenStream(body)
    response = Response(
        status, stream=stream, headers={"content-type": "application/json"}
    )
    if failure == "network":
        transport.send.side_effect = ConnectError("private-response")
    else:
        transport.send.return_value = response
    error = OidcUnavailable if failure in ("busy", "network") else OidcRejected

    with pytest.raises(error) as rejected:
        await flow.finish(transport, **request)
    with pytest.raises(OidcRejected):
        await flow.finish(transport, **request)

    assert rejected.value.__context__ is None
    assert "private" not in str(rejected.value)
    transport.send.assert_awaited_once()
    if failure != "network":
        assert response.is_closed
        assert stream.closed


@pytest.mark.asyncio
async def test_cancellation_releases_capacity_without_reviving_the_login(
    client: OidcClient,
) -> None:
    flow = OidcSignIn(client, AuthorityClock())
    pending = [flow.begin() for _ in range(CAPACITY)]
    first = pending[0]
    state = dict(parse_qsl(urlsplit(first.location).query))["state"]
    transport = create_autospec(AsyncClient, instance=True)
    stream = TokenStream(b"", pause=True)
    transport.send.return_value = Response(
        200, stream=stream, headers={"content-type": "application/json"}
    )
    operation = asyncio.create_task(
        flow.finish(
            transport,
            state=state,
            browser_binding=first.browser_binding,
            code="example",
        )
    )
    await asyncio.wait_for(stream.entered.wait(), 5)

    with pytest.raises(OidcUnavailable):
        flow.begin()
    operation.cancel()
    with pytest.raises(asyncio.CancelledError):
        await operation
    replacement = flow.begin()

    assert replacement != first
    assert stream.closed
    with pytest.raises(OidcRejected):
        await flow.finish(
            transport,
            state=state,
            browser_binding=first.browser_binding,
            code="example",
        )
    transport.send.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["expired", "closed"])
async def test_an_in_flight_exchange_cannot_outlive_its_login(
    client: OidcClient, signer: RSAPrivateKey, reason: str
) -> None:
    clock = AuthorityClock()
    flow = OidcSignIn(client, clock)
    redirect = flow.begin()
    query = dict(parse_qsl(urlsplit(redirect.location).query))
    transport = create_autospec(AsyncClient, instance=True)
    token = issued(signer, query["nonce"], {"exp": NOW + 3600})

    async def respond(*args: object, **kwargs: object) -> Response:
        if reason == "expired":
            clock.moment += LOGIN_LIFETIME
        else:
            flow.close()
        return Response(200, json=token)

    transport.send.side_effect = respond

    with pytest.raises(OidcRejected):
        await flow.finish(
            transport,
            state=query["state"],
            browser_binding=redirect.browser_binding,
            code="example",
        )

    transport.send.assert_awaited_once()


@pytest.mark.parametrize("bad", ["duplicate", "refresh", "empty", "access", "error"])
def test_exchange_requires_an_unambiguous_id_token_response(
    signer: RSAPrivateKey, client: OidcClient, bad: str
) -> None:
    token = issued(signer, "nonce")
    if bad == "refresh":
        token["refresh_token"] = token["access_token"]
    if bad == "empty":
        token.pop("id_token")
    if bad == "access":
        token.pop("access_token")
    if bad == "error":
        token["error"] = "unavailable"
    body = json.dumps(token).encode()
    if bad == "duplicate":
        body = b'{"token_type":"Bearer",' + body[1:]

    with pytest.raises(OidcRejected) as rejected:
        verify_token_response(client, body, "nonce", NOW)

    assert "local-test-access" not in str(rejected.value)
    assert rejected.value.__context__ is None
