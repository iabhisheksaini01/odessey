from datetime import UTC, datetime

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)
from gateway_fakes import NOW, SIGNING_KEY, caller, worker
from urmp_contracts.envelopes import (
    CALLER_TOKEN_ALGORITHM,
    CALLER_TOKEN_AUDIENCE,
    CALLER_TOKEN_ISSUER,
    CALLER_TOKEN_MAX_SECONDS,
)
from urmp_contracts.errors import ConfigError
from urmp_control.tokens import issue_caller_token, load_signing_key

pytestmark = pytest.mark.unit


def claims_of(token: str) -> dict[str, object]:
    decoded: dict[str, object] = jwt.decode(token, options={"verify_signature": False})
    return decoded


def test_token_carries_caller_claims_and_registered_claims() -> None:
    claims = claims_of(issue_caller_token(caller(), SIGNING_KEY, now=NOW, ttl_seconds=600))
    assert claims["principal"] == "agent:repo_agent"
    assert claims["skill"] == "ado/repo.core@0.1.0"
    assert (claims["iss"], claims["aud"]) == (CALLER_TOKEN_ISSUER, CALLER_TOKEN_AUDIENCE)
    assert claims["exp"] == int(NOW.timestamp()) + 600
    assert claims["iat"] == int(NOW.timestamp())


def test_unset_optional_fields_are_left_out() -> None:
    claims = claims_of(issue_caller_token(caller(), SIGNING_KEY, now=NOW))
    assert "manifest_hash" not in claims
    assert "operation_id" not in claims


def test_worker_token_carries_manifest_and_operation() -> None:
    claims = claims_of(issue_caller_token(worker(), SIGNING_KEY, now=NOW))
    assert claims["manifest_hash"] == worker().manifest_hash
    assert claims["operation_id"] == worker().operation_id


def test_each_token_has_a_unique_id() -> None:
    first = claims_of(issue_caller_token(caller(), SIGNING_KEY, now=NOW))
    second = claims_of(issue_caller_token(caller(), SIGNING_KEY, now=NOW))
    assert first["jti"] != second["jti"]


def test_token_is_signed_with_the_pinned_algorithm() -> None:
    header = jwt.get_unverified_header(issue_caller_token(caller(), SIGNING_KEY, now=NOW))
    assert header["alg"] == CALLER_TOKEN_ALGORITHM


@pytest.mark.parametrize("ttl", [0, -5, CALLER_TOKEN_MAX_SECONDS + 1])
def test_lifetime_outside_the_limit_is_refused(ttl: int) -> None:
    with pytest.raises(ValueError, match="ttl_seconds"):
        issue_caller_token(caller(), SIGNING_KEY, now=NOW, ttl_seconds=ttl)


def test_naive_time_is_refused() -> None:
    with pytest.raises(ValueError, match="timezone"):
        issue_caller_token(caller(), SIGNING_KEY, now=datetime(2026, 12, 3, 10, 0))


def test_aware_non_utc_time_gives_the_same_epoch() -> None:
    local = NOW.astimezone(UTC)
    assert claims_of(issue_caller_token(caller(), SIGNING_KEY, now=local))["iat"] == int(
        NOW.timestamp()
    )


class TestSigningKey:
    def test_pem_ec_private_key_loads(self) -> None:
        pem = SIGNING_KEY.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode(
            "ascii"
        )
        key = load_signing_key(pem)
        token = issue_caller_token(caller(), key, now=NOW)
        jwt.decode(
            token,
            SIGNING_KEY.public_key(),
            algorithms=[CALLER_TOKEN_ALGORITHM],
            audience=CALLER_TOKEN_AUDIENCE,
            options={"verify_exp": False},
        )

    def test_public_key_is_refused(self) -> None:
        pem = SIGNING_KEY.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
        with pytest.raises(ConfigError, match="PEM private key"):
            load_signing_key(pem.decode("ascii"))

    def test_text_that_is_not_a_key_is_refused_without_echo(self) -> None:
        with pytest.raises(ConfigError) as caught:
            load_signing_key("not-a-key-value")
        assert "not-a-key-value" not in str(caught.value)

    def test_rsa_key_is_refused(self) -> None:
        rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = rsa_key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
        with pytest.raises(ConfigError, match="P-256"):
            load_signing_key(pem.decode("ascii"))

    def test_ec_key_on_another_curve_is_refused(self) -> None:
        other = ec.generate_private_key(ec.SECP384R1())
        pem = other.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
        with pytest.raises(ConfigError, match="P-256"):
            load_signing_key(pem.decode("ascii"))
