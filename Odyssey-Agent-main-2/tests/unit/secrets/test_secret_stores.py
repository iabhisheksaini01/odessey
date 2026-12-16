import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING

import boto3
import pytest
from botocore.config import Config
from botocore.stub import Stubber
from pydantic import SecretStr
from urmp_contracts.errors import (
    SecretAccessDeniedError,
    SecretBackendUnavailableError,
    SecretRefError,
)
from urmp_contracts.secret_ref import SecretRef
from urmp_secrets.store import AwsSecretsManagerStore, FileSecretStore

if TYPE_CHECKING:
    from mypy_boto3_secretsmanager import SecretsManagerClient

pytestmark = pytest.mark.unit

# Secrets the platform makes (ADR-076): a GitHub webhook's new secret, stored before the
# webhook is created, read again by a retry so a webhook never gets two secrets.
PATH = "urmp/contoso-poc/webhook/contoso-target/payments-api/2f6ea4d1"
VALUE = SecretStr("generated-value-1")


class TestFileStore:
    def test_a_stored_secret_is_read_back_by_its_ref(self, tmp_path: Path) -> None:
        store = FileSecretStore(tmp_path)
        ref = store.put(PATH, VALUE)
        assert ref == SecretRef("file", PATH)
        found = store.get(PATH)
        assert found is not None
        assert found.get_secret_value() == "generated-value-1"

    def test_a_missing_secret_is_none(self, tmp_path: Path) -> None:
        assert FileSecretStore(tmp_path).get(PATH) is None

    def test_only_the_owner_can_read_the_file(self, tmp_path: Path) -> None:
        FileSecretStore(tmp_path).put(PATH, VALUE)
        mode = stat.S_IMODE(os.stat(tmp_path / PATH).st_mode)
        assert mode == 0o600

    def test_a_file_already_readable_by_others_is_made_private(self, tmp_path: Path) -> None:
        target = tmp_path / PATH
        target.parent.mkdir(parents=True)
        target.write_text("old", encoding="utf-8")
        target.chmod(0o644)
        FileSecretStore(tmp_path).put(PATH, VALUE)
        assert stat.S_IMODE(os.stat(target).st_mode) == 0o600

    def test_putting_again_replaces_the_value(self, tmp_path: Path) -> None:
        store = FileSecretStore(tmp_path)
        store.put(PATH, VALUE)
        store.put(PATH, SecretStr("generated-value-2"))
        found = store.get(PATH)
        assert found is not None
        assert found.get_secret_value() == "generated-value-2"

    @pytest.mark.parametrize("path", ["../outside", "a/../../b", "/etc/x", ".hidden"])
    def test_a_path_cannot_leave_the_store(self, tmp_path: Path, path: str) -> None:
        with pytest.raises(SecretRefError):
            FileSecretStore(tmp_path).put(path, VALUE)


def make_client() -> "SecretsManagerClient":
    return boto3.client(
        "secretsmanager",
        region_name="ap-south-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",  # noqa: S106  fake credentials for an offline client
        config=Config(retries={"max_attempts": 0}),
    )


class TestAwsStore:
    def test_a_new_secret_is_created(self) -> None:
        client = make_client()
        with Stubber(client) as stub:
            stub.add_response("create_secret", {"Name": PATH},
                              {"Name": PATH, "SecretString": "generated-value-1"})  # fmt: skip
            ref = AwsSecretsManagerStore(client).put(PATH, VALUE)
            stub.assert_no_pending_responses()
        assert ref == SecretRef("aws-sm", PATH)

    def test_an_existing_secret_gets_a_new_value(self) -> None:
        client = make_client()
        with Stubber(client) as stub:
            stub.add_client_error("create_secret", "ResourceExistsException")
            stub.add_response("put_secret_value", {"Name": PATH},
                              {"SecretId": PATH, "SecretString": "generated-value-1"})  # fmt: skip
            AwsSecretsManagerStore(client).put(PATH, VALUE)
            stub.assert_no_pending_responses()

    def test_a_missing_secret_is_none(self) -> None:
        client = make_client()
        with Stubber(client) as stub:
            stub.add_client_error("get_secret_value", "ResourceNotFoundException")
            assert AwsSecretsManagerStore(client).get(PATH) is None

    def test_a_stored_secret_is_read(self) -> None:
        client = make_client()
        with Stubber(client) as stub:
            stub.add_response("get_secret_value", {"SecretString": "generated-value-1"},
                              {"SecretId": PATH})  # fmt: skip
            found = AwsSecretsManagerStore(client).get(PATH)
        assert found is not None
        assert found.get_secret_value() == "generated-value-1"

    def test_access_denied_and_throttling_keep_their_meaning(self) -> None:
        client = make_client()
        with Stubber(client) as stub:
            stub.add_client_error("create_secret", "AccessDeniedException")
            with pytest.raises(SecretAccessDeniedError):
                AwsSecretsManagerStore(client).put(PATH, VALUE)
            stub.add_client_error("create_secret", "ThrottlingException")
            with pytest.raises(SecretBackendUnavailableError):
                AwsSecretsManagerStore(client).put(PATH, VALUE)

    def test_the_value_is_not_in_an_error_message(self) -> None:
        client = make_client()
        with Stubber(client) as stub:
            stub.add_client_error("create_secret", "InternalServiceError")
            with pytest.raises(SecretBackendUnavailableError) as caught:
                AwsSecretsManagerStore(client).put(PATH, VALUE)
        assert "generated-value" not in str(caught.value)
