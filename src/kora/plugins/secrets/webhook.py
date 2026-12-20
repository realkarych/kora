import base64
import hmac

from kora.protocols.secret_value import SecretValue


def verify_webhook_secret(
    secret: SecretValue, signed_payload: bytes, signatures: str
) -> bool:
    value = secret.reveal()
    if not value.startswith("whsec_"):
        return False
    encoded = value.removeprefix("whsec_")
    key = base64.b64decode(encoded, validate=True)
    if not 24 <= len(key) <= 64 or base64.b64encode(key).decode() != encoded:
        return False
    digest = hmac.digest(key, signed_payload, "sha256")
    expected = "v1," + base64.b64encode(digest).decode()
    matched = False
    for signature in signatures.split(" "):
        matched |= hmac.compare_digest(signature, expected)
    return matched
