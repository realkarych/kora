import asyncio
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256
from hmac import compare_digest
from secrets import token_urlsafe
from urllib.parse import urlencode

import httpx
from anyio import CancelScope

from kora.observability.errors import raise_safe
from kora.plugins.authentication.oidc_identity import (
    RESPONSE_LIMIT,
    OidcClient,
    OidcIdentity,
    OidcRejected,
    base64url,
    verify_token_response,
)
from kora.protocols.time import Clock

CAPACITY = 128
LOGIN_LIFETIME = timedelta(minutes=5)
RANDOM_VALUE = re.compile("[A-Za-z0-9_-]{43}")
CODE = re.compile("[!-~]{1,2048}")


class OidcUnavailable(RuntimeError):
    def __init__(self) -> None:
        super().__init__("Sign-in is unavailable.")


@dataclass(frozen=True, slots=True)
class AuthorizationRedirect:
    location: str = field(repr=False)
    browser_binding: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class _Login:
    binding_digest: bytes = field(repr=False)
    verifier: str = field(repr=False)
    nonce: str = field(repr=False)
    expires: datetime


async def _exchange(
    transport: httpx.AsyncClient, client: OidcClient, code: str, login: _Login
) -> bytes:
    request = httpx.Request(
        "POST",
        client.token_endpoint,
        headers={"Accept": "application/json", "Accept-Encoding": "identity"},
        data={
            "grant_type": "authorization_code",
            "redirect_uri": client.redirect_uri,
            "client_id": client.client_id,
            "code": code,
            "code_verifier": login.verifier,
        },
    )
    response = await transport.send(
        request, stream=True, auth=None, follow_redirects=False
    )
    try:
        if response.status_code >= 500 or response.status_code == 429:
            raise OidcUnavailable()
        media = response.headers.get("content-type", "").partition(";")[0]
        if (
            response.status_code != 200
            or media.strip().lower() != "application/json"
            or response.headers.get("content-encoding", "identity") != "identity"
        ):
            raise OidcRejected()
        body = bytearray()
        async for chunk in response.aiter_bytes():
            if len(chunk) > RESPONSE_LIMIT - len(body):
                raise OidcRejected()
            body.extend(chunk)
        return bytes(body)
    finally:
        with CancelScope(shield=True):
            await response.aclose()


class OidcSignIn:
    def __init__(self, client: OidcClient, clock: Clock) -> None:
        self._client = client
        self._clock = clock
        self._pending: dict[str, _Login] = {}
        self._active = 0
        self._closed = False

    def close(self) -> None:
        self._closed = True
        self._pending.clear()

    def begin(self) -> AuthorizationRedirect:
        now = self._clock.now()
        self._pending = {
            state: pending
            for state, pending in self._pending.items()
            if now < pending.expires
        }
        if self._closed or len(self._pending) + self._active >= CAPACITY:
            raise OidcUnavailable()
        state = token_urlsafe(32)
        if state in self._pending:
            raise OidcUnavailable()
        browser_binding = token_urlsafe(32)
        login = _Login(
            sha256(browser_binding.encode("ascii")).digest(),
            token_urlsafe(32),
            token_urlsafe(32),
            now + LOGIN_LIFETIME,
        )
        challenge = base64url(sha256(login.verifier.encode("ascii")).digest())
        query = urlencode(
            {
                "response_type": "code",
                "scope": "openid",
                "client_id": self._client.client_id,
                "redirect_uri": self._client.redirect_uri,
                "state": state,
                "nonce": login.nonce,
                "code_challenge_method": "S256",
                "code_challenge": challenge,
            }
        )
        self._pending[state] = login
        return AuthorizationRedirect(
            self._client.authorization_endpoint + "?" + query, browser_binding
        )

    async def finish(
        self,
        transport: httpx.AsyncClient,
        *,
        state: str,
        browser_binding: str,
        code: str,
    ) -> OidcIdentity:
        if (
            type(state) is not str
            or type(browser_binding) is not str
            or type(code) is not str
            or not RANDOM_VALUE.fullmatch(state)
            or not RANDOM_VALUE.fullmatch(browser_binding)
            or not CODE.fullmatch(code)
        ):
            raise OidcRejected()
        login = self._pending.get(state)
        if login is None or not compare_digest(
            login.binding_digest, sha256(browser_binding.encode("ascii")).digest()
        ):
            raise OidcRejected()
        del self._pending[state]
        if self._clock.now() >= login.expires:
            raise OidcRejected()
        self._active += 1
        try:
            async with asyncio.timeout(5):
                body = await _exchange(transport, self._client, code, login)
            now = self._clock.now()
            if self._closed or now >= login.expires:
                raise OidcRejected()
            return verify_token_response(
                self._client, body, login.nonce, now.timestamp()
            )
        except (TimeoutError, httpx.HTTPError):
            raise_safe(OidcUnavailable())
        finally:
            self._active -= 1
