import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError
from pydantic import SecretStr
from urmp_contracts.errors import (
    SecretAccessDeniedError,
    SecretBackendUnavailableError,
    SecretRefError,
)
from urmp_contracts.secret_ref import SecretRef

from urmp_secrets.aws_sm import NOT_FOUND, _from_client_error

if TYPE_CHECKING:
    from mypy_boto3_secretsmanager import SecretsManagerClient


# Secrets the platform makes itself, such as a GitHub webhook's new secret (ADR-076). A path is
# a secret ref path; get answers None for a secret never stored, so a retry reuses the first
# value instead of making a second one.
class SecretStore(Protocol):
    def ref(self, path: str) -> SecretRef: ...

    def get(self, path: str) -> SecretStr | None: ...

    def put(self, path: str, value: SecretStr) -> SecretRef: ...


# Local development: one file per secret under root, readable by its owner only. Deployed
# profiles use aws-sm.
@dataclass(frozen=True, slots=True)
class FileSecretStore:
    root: Path

    def ref(self, path: str) -> SecretRef:
        return SecretRef("file", path)

    def _file(self, path: str) -> Path:
        SecretRef("file", path)
        found = (self.root / path).resolve()
        if not found.is_relative_to(self.root.resolve()):
            raise SecretRefError("secret path leaves the store")
        return found

    def get(self, path: str) -> SecretStr | None:
        found = self._file(path)
        return SecretStr(found.read_text("utf-8")) if found.is_file() else None

    def put(self, path: str, value: SecretStr) -> SecretRef:
        found = self._file(path)
        found.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(found, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(value.get_secret_value())
        os.chmod(found, 0o600)
        return SecretRef("file", path)


@dataclass(frozen=True, slots=True)
class AwsSecretsManagerStore:
    client: "SecretsManagerClient" = field(repr=False)

    def ref(self, path: str) -> SecretRef:
        return SecretRef("aws-sm", path)

    def get(self, path: str) -> SecretStr | None:
        ref = SecretRef("aws-sm", path)
        try:
            response = self.client.get_secret_value(SecretId=path)
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code", "")
            if code in NOT_FOUND:
                return None
            raise _from_client_error(ref, code) from error
        except (BotoCoreError, NoCredentialsError) as error:
            raise _unreachable(ref, error) from error
        value = response.get("SecretString")
        return SecretStr(value) if value is not None else None

    def put(self, path: str, value: SecretStr) -> SecretRef:
        ref = SecretRef("aws-sm", path)
        secret = value.get_secret_value()
        try:
            try:
                self.client.create_secret(Name=path, SecretString=secret)
            except ClientError as error:
                if error.response.get("Error", {}).get("Code") != "ResourceExistsException":
                    raise
                self.client.put_secret_value(SecretId=path, SecretString=secret)
        except ClientError as error:
            raise _from_client_error(ref, error.response.get("Error", {}).get("Code", "")) from None
        except (BotoCoreError, NoCredentialsError) as error:
            raise _unreachable(ref, error) from None
        return ref


def _unreachable(ref: SecretRef, error: Exception) -> Exception:
    if isinstance(error, NoCredentialsError):
        return SecretAccessDeniedError(f"{ref}: no aws credentials available")
    return SecretBackendUnavailableError(f"{ref}: secrets manager unreachable")
