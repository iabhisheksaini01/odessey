from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import boto3
import pytest
from botocore.config import Config
from botocore.stub import Stubber
from urmp_contracts.errors import (
    SecretAccessDeniedError,
    SecretBackendError,
    SecretBackendUnavailableError,
    SecretNotFoundError,
    UrmpError,
)
from urmp_contracts.secret_ref import SecretRef
from urmp_secrets.aws_sm import AwsSecretsManagerBackend

if TYPE_CHECKING:
    from mypy_boto3_secretsmanager import SecretsManagerClient

pytestmark = pytest.mark.unit

REF = SecretRef.parse("secret://aws-sm/urmp/poc/ado-pat")
AWS_NAME = "urmp/poc/ado-pat"
FAKE_VALUE = "token-value-123"
ARN = "arn:aws:secretsmanager:ap-south-1:111111111111:secret:urmp/poc/ado-pat-AbCdEf"


def make_client(endpoint_url: str | None = None) -> "SecretsManagerClient":
    return boto3.client(
        "secretsmanager",
        region_name="ap-south-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",  # noqa: S106  fake credentials for an offline client
        endpoint_url=endpoint_url,
        config=Config(retries={"max_attempts": 0}, connect_timeout=1, read_timeout=1),
    )


@pytest.fixture
def client() -> "SecretsManagerClient":
    return make_client()


@pytest.fixture
def stubber(client: "SecretsManagerClient") -> Iterator[Stubber]:
    with Stubber(client) as stub:
        yield stub
        stub.assert_no_pending_responses()


def test_returns_the_secret_string(client: "SecretsManagerClient", stubber: Stubber) -> None:
    stubber.add_response(
        "get_secret_value",
        {"ARN": ARN, "Name": AWS_NAME, "SecretString": FAKE_VALUE},
        {"SecretId": AWS_NAME},
    )
    assert AwsSecretsManagerBackend(client).fetch(REF) == FAKE_VALUE


@pytest.mark.parametrize(
    ("aws_code", "expected", "retryable"),
    [
        ("ResourceNotFoundException", SecretNotFoundError, False),
        ("InvalidRequestException", SecretNotFoundError, False),
        ("AccessDeniedException", SecretAccessDeniedError, False),
        ("DecryptionFailure", SecretAccessDeniedError, False),
        ("ThrottlingException", SecretBackendUnavailableError, True),
        ("InternalServiceError", SecretBackendUnavailableError, True),
        ("SomethingNew", SecretBackendError, False),
    ],
)
def test_aws_errors_map_to_the_error_taxonomy(
    client: "SecretsManagerClient",
    stubber: Stubber,
    aws_code: str,
    expected: type[UrmpError],
    retryable: bool,
) -> None:
    stubber.add_client_error("get_secret_value", service_error_code=aws_code)
    with pytest.raises(expected, match="secret://aws-sm/urmp/poc/ado-pat") as caught:
        AwsSecretsManagerBackend(client).fetch(REF)
    assert caught.value.retryable is retryable


def test_binary_only_secret_is_rejected(client: "SecretsManagerClient", stubber: Stubber) -> None:
    stubber.add_response(
        "get_secret_value",
        {"ARN": ARN, "Name": AWS_NAME, "SecretBinary": b"\x00\x01"},
        {"SecretId": AWS_NAME},
    )
    with pytest.raises(SecretBackendError, match="no string value"):
        AwsSecretsManagerBackend(client).fetch(REF)


def test_missing_credentials_are_access_denied_not_retryable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    client = boto3.session.Session().client("secretsmanager", region_name="ap-south-1")
    with pytest.raises(SecretAccessDeniedError, match="credentials") as caught:
        AwsSecretsManagerBackend(client).fetch(REF)
    assert caught.value.retryable is False


def test_unreachable_endpoint_is_retryable() -> None:
    client = make_client(endpoint_url="http://127.0.0.1:9")
    with pytest.raises(SecretBackendUnavailableError) as caught:
        AwsSecretsManagerBackend(client).fetch(REF)
    assert caught.value.retryable is True
