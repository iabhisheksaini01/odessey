import uuid
from datetime import datetime

import jwt
from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, EllipticCurvePrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from urmp_contracts.envelopes import (
    CALLER_TOKEN_ALGORITHM,
    CALLER_TOKEN_AUDIENCE,
    CALLER_TOKEN_ISSUER,
    CALLER_TOKEN_MAX_SECONDS,
    CallerContext,
)
from urmp_contracts.errors import ConfigError

DEFAULT_TTL_SECONDS = 900


# One token per agent invocation or worker operation batch (doc 10, 2.3). The key is local for
# the POC and moves to KMS signing later (ADR-011).
def issue_caller_token(
    caller: CallerContext,
    key: EllipticCurvePrivateKey,
    *,
    now: datetime,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> str:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if not 0 < ttl_seconds <= CALLER_TOKEN_MAX_SECONDS:
        raise ValueError(f"ttl_seconds must be between 1 and {CALLER_TOKEN_MAX_SECONDS}")
    issued = int(now.timestamp())
    claims = {
        **caller.model_dump(mode="json", exclude_none=True),
        "iss": CALLER_TOKEN_ISSUER,
        "aud": CALLER_TOKEN_AUDIENCE,
        "iat": issued,
        "exp": issued + ttl_seconds,
        "jti": uuid.uuid4().hex,
    }
    return jwt.encode(claims, key, algorithm=CALLER_TOKEN_ALGORITHM)


# ES256 needs a P-256 key. The PEM text is never echoed: it is the secret.
def load_signing_key(pem: str) -> EllipticCurvePrivateKey:
    try:
        key = load_pem_private_key(pem.encode("ascii"), password=None)
    except (ValueError, TypeError, UnicodeEncodeError):
        raise ConfigError("caller token signing key is not a PEM private key") from None
    if not isinstance(key, EllipticCurvePrivateKey) or not isinstance(key.curve, SECP256R1):
        raise ConfigError("caller token signing key must be an EC P-256 key")
    return key
