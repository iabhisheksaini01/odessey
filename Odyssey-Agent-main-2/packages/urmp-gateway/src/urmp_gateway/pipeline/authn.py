from dataclasses import dataclass

import jwt
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePublicKey
from pydantic import ValidationError
from urmp_contracts.envelopes import (
    CALLER_TOKEN_ALGORITHM,
    CALLER_TOKEN_AUDIENCE,
    CALLER_TOKEN_ISSUER,
    CALLER_TOKEN_MAX_SECONDS,
    CallerContext,
)

from urmp_gateway.errors import denied

REGISTERED_CLAIMS = ("iss", "aud", "iat", "exp", "jti")
LEEWAY_SECONDS = 30


# Pipeline steps 1-2. mTLS between services comes with deployment (ADR-011). Every failure
# gives the same code and a fixed message: the token text is never echoed.
@dataclass(frozen=True, slots=True)
class CallerTokenVerifier:
    public_key: EllipticCurvePublicKey

    def verify(self, token: str) -> CallerContext:
        try:
            claims = jwt.decode(
                token,
                self.public_key,
                algorithms=[CALLER_TOKEN_ALGORITHM],
                audience=CALLER_TOKEN_AUDIENCE,
                issuer=CALLER_TOKEN_ISSUER,
                leeway=LEEWAY_SECONDS,
                options={"require": list(REGISTERED_CLAIMS)},
            )
        except jwt.PyJWTError:
            raise denied("caller token is invalid") from None
        if claims["exp"] - claims["iat"] > CALLER_TOKEN_MAX_SECONDS:
            raise denied("caller token lifetime is longer than allowed")
        return _caller(claims)


def _caller(claims: dict[str, object]) -> CallerContext:
    fields = {k: v for k, v in claims.items() if k not in REGISTERED_CLAIMS}
    try:
        return CallerContext.model_validate(fields)
    except ValidationError:
        raise denied("caller token claims are not a valid caller context") from None
