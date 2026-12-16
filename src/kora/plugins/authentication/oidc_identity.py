import base64
import re
from dataclasses import dataclass, field
from hashlib import sha256
from hmac import compare_digest
from urllib.parse import urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey

from kora.ir.json import JsonObject, fits_utf8
from kora.ir.vcs_ref_json import decode_strict_json
from kora.observability.errors import raise_safe

RESPONSE_LIMIT = 64 * 1024
JWT_LIMIT = 16 * 1024
SEGMENT = re.compile("[A-Za-z0-9_-]+")
BEARER = re.compile("[A-Za-z0-9._~+/-]+=*")


class OidcRejected(ValueError):
    def __init__(self) -> None:
        super().__init__("The sign-in was rejected.")


def _text(value: object, limit: int) -> str:
    if (
        type(value) is not str
        or not 1 <= len(value) <= limit
        or "\x00" in value
        or not fits_utf8(value, limit)
    ):
        raise OidcRejected()
    return value


def _require_endpoint(value: str) -> None:
    _text(value, 2048)
    if (
        not value.startswith("https://")
        or not value.isascii()
        or any(c in value for c in "?#\\")
        or not value.isprintable()
        or any(c.isspace() for c in value)
    ):
        raise OidcRejected()
    try:
        url = urlsplit(value)
        if (
            url.hostname
            and url.username is None
            and url.port != 0
            and not url.netloc.endswith(":")
            and httpx.URL(value).host
        ):
            return
    except (ValueError, httpx.InvalidURL):
        raise_safe(OidcRejected())
    raise OidcRejected()


@dataclass(frozen=True, slots=True)
class OidcIdentity:
    issuer: str = field(repr=False)
    subject: str = field(repr=False)

    def __post_init__(self) -> None:
        _require_endpoint(self.issuer)
        if not _text(self.subject, 255).isascii():
            raise OidcRejected()


def _supported_key(value: object) -> bool:
    return isinstance(value, RSAPublicKey) and value.key_size in (2048, 3072, 4096)


@dataclass(frozen=True, slots=True)
class OidcClient:
    issuer: str
    client_id: str
    authorization_endpoint: str
    token_endpoint: str
    redirect_uri: str
    signing_key: RSAPublicKey = field(repr=False)

    def __post_init__(self) -> None:
        for endpoint in (
            self.issuer,
            self.authorization_endpoint,
            self.token_endpoint,
            self.redirect_uri,
        ):
            _require_endpoint(endpoint)
        _text(self.client_id, 255)
        if (
            not self.client_id.isascii()
            or not self.client_id.isprintable()
            or not _supported_key(self.signing_key)
        ):
            raise OidcRejected()


def base64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _document(segment: str) -> JsonObject:
    raw = base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
    value = decode_strict_json(raw, JWT_LIMIT, 16)
    if not isinstance(value, dict) or segment != base64url(raw):
        raise OidcRejected()
    return value


def _signed_claims(client: OidcClient, token: str) -> JsonObject:
    parts = token.split(".")
    if len(parts) != 3 or not all(SEGMENT.fullmatch(part) for part in parts):
        raise OidcRejected()
    header = _document(parts[0])
    if (
        header.get("alg") != "RS256"
        or header.get("typ", "JWT") != "JWT"
        or header.keys() - {"kid", "typ", "alg"}
    ):
        raise OidcRejected()
    claims = _document(parts[1])
    jwt.decode(
        token,
        client.signing_key,
        algorithms=["RS256"],
        issuer=client.issuer,
        audience=client.client_id,
        options={
            "require": ["iss", "aud", "exp", "iat", "sub", "nonce"],
            "verify_exp": False,
            "verify_iat": False,
            "verify_nbf": False,
        },
    )
    return claims


def _validate_claims(
    client: OidcClient, claims: JsonObject, nonce: str, now: float
) -> OidcIdentity:
    issued = claims["iat"]
    expires = claims["exp"]
    earliest = claims.get("nbf", issued)
    echoed = claims["nonce"]
    audience = claims["aud"]
    if (
        claims["iss"] != client.issuer
        or (audience != client.client_id and audience != [client.client_id])
        or claims.get("azp", client.client_id) != client.client_id
        or type(echoed) is not str
        or not echoed.isascii()
        or not compare_digest(echoed, nonce)
        or type(issued) is not int
        or type(expires) is not int
        or type(earliest) is not int
        or not issued <= now < expires
        or earliest > now
    ):
        raise OidcRejected()
    return OidcIdentity(client.issuer, _text(claims["sub"], 255))


def verify_token_response(
    client: OidcClient, body: bytes, nonce: str, now: float
) -> OidcIdentity:
    document = decode_strict_json(body, RESPONSE_LIMIT, 16)
    if (
        not isinstance(document, dict)
        or "error" in document
        or "refresh_token" in document
        or not isinstance(token_type := document.get("token_type"), str)
        or token_type.lower() != "bearer"
    ):
        raise OidcRejected()
    access = _text(document.get("access_token"), RESPONSE_LIMIT)
    if not BEARER.fullmatch(access):
        raise OidcRejected()
    try:
        claims = _signed_claims(client, _text(document.get("id_token"), JWT_LIMIT))
        if "at_hash" in claims:
            expected = base64url(sha256(access.encode("ascii")).digest()[:16])
            if claims["at_hash"] != expected:
                raise OidcRejected()
        return _validate_claims(client, claims, nonce, now)
    except (jwt.PyJWTError, ValueError, TypeError, OverflowError):
        raise_safe(OidcRejected())
