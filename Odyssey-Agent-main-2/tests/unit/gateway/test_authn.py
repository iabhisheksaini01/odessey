import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pytest
from gateway_fakes import OTHER_KEY, SIGNING_KEY, caller, expired_token, token, worker
from urmp_contracts.envelopes import (
    CALLER_TOKEN_AUDIENCE,
    CALLER_TOKEN_ISSUER,
    CALLER_TOKEN_MAX_SECONDS,
    ToolErrorCode,
)
from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.authn import CallerTokenVerifier

pytestmark = pytest.mark.unit

VERIFIER = CallerTokenVerifier(SIGNING_KEY.public_key())


def raw_token(overrides: dict[str, Any], *, drop: tuple[str, ...] = (), alg: str = "ES256") -> str:
    now = int(datetime.now(UTC).timestamp())
    claims: dict[str, Any] = {
        **caller().model_dump(mode="json", exclude_none=True),
        "iss": CALLER_TOKEN_ISSUER,
        "aud": CALLER_TOKEN_AUDIENCE,
        "iat": now,
        "exp": now + 600,
        "jti": uuid.uuid4().hex,
        **overrides,
    }
    for name in drop:
        claims.pop(name)
    return jwt.encode(claims, SIGNING_KEY, algorithm=alg)


def denied(value: str) -> GatewayError:
    with pytest.raises(GatewayError) as caught:
        VERIFIER.verify(value)
    assert caught.value.code is ToolErrorCode.AUTHZ_DENIED
    return caught.value


def test_valid_agent_token_gives_its_caller_context() -> None:
    assert VERIFIER.verify(token(caller())) == caller()


def test_valid_worker_token_gives_its_caller_context() -> None:
    assert VERIFIER.verify(token(worker())) == worker()


def test_token_signed_by_another_key_is_denied() -> None:
    denied(token(caller(), key=OTHER_KEY))


def test_expired_token_is_denied() -> None:
    denied(expired_token(caller()))


def test_unsigned_token_is_denied() -> None:
    unsigned = jwt.encode(caller().model_dump(mode="json"), key="", algorithm="none")
    denied(unsigned)


def test_symmetric_algorithm_is_denied() -> None:
    hs = jwt.encode({"principal": "agent:x"}, "k" * 32, algorithm="HS256")
    denied(hs)


@pytest.mark.parametrize("claim", ["iss", "aud"])
def test_wrong_issuer_or_audience_is_denied(claim: str) -> None:
    denied(raw_token({claim: "someone-else"}))


@pytest.mark.parametrize("claim", ["exp", "iat", "jti", "iss", "aud"])
def test_missing_registered_claim_is_denied(claim: str) -> None:
    denied(raw_token({}, drop=(claim,)))


def test_lifetime_above_the_limit_is_denied() -> None:
    now = int(datetime.now(UTC).timestamp())
    error = denied(raw_token({"iat": now, "exp": now + CALLER_TOKEN_MAX_SECONDS + 60}))
    assert "lifetime" in error.message


def test_claims_that_break_caller_rules_are_denied() -> None:
    error = denied(raw_token({"role": "execute"}))
    assert "caller" in error.message


def test_unknown_claim_is_denied() -> None:
    denied(raw_token({"scope": "everything"}))


def test_garbage_is_denied_without_echoing_it() -> None:
    error = denied("not-a-jwt-but-maybe-a-secret")
    assert "maybe-a-secret" not in error.message


def test_token_issued_in_the_future_is_denied() -> None:
    later = int((datetime.now(UTC) + timedelta(hours=1)).timestamp())
    denied(raw_token({"iat": later, "exp": later + 600}))
