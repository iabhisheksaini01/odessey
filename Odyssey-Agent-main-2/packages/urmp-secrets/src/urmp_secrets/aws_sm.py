from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import boto3
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError
from urmp_contracts.errors import (
    SecretAccessDeniedError,
    SecretBackendError,
    SecretBackendUnavailableError,
    SecretNotFoundError,
    UrmpError,
)
from urmp_contracts.secret_ref import SecretRef

if TYPE_CHECKING:
    from mypy_boto3_secretsmanager import SecretsManagerClient

# InvalidRequestException is what AWS returns for a secret that is scheduled for deletion.
NOT_FOUND = frozenset({"ResourceNotFoundException", "InvalidRequestException"})
ACCESS_DENIED = frozenset({"AccessDeniedException", "DecryptionFailure"})
UNAVAILABLE = frozenset({"ThrottlingException", "InternalServiceError"})


@dataclass(frozen=True, slots=True)
class AwsSecretsManagerBackend:
    client: "SecretsManagerClient" = field(repr=False)

    def fetch(self, ref: SecretRef) -> str:
        try:
            response = self.client.get_secret_value(SecretId=ref.path)
        except ClientError as error:
            raise _from_client_error(
                ref, error.response.get("Error", {}).get("Code", "")
            ) from error
        except NoCredentialsError as error:
            raise SecretAccessDeniedError(f"{ref}: no aws credentials available") from error
        except BotoCoreError as error:
            raise SecretBackendUnavailableError(
                f"{ref}: secrets manager unreachable ({type(error).__name__})"
            ) from error
        value = response.get("SecretString")
        if value is None:
            raise SecretBackendError(f"{ref}: secret has no string value")
        return value


def _from_client_error(ref: SecretRef, code: str) -> UrmpError:
    if code in NOT_FOUND:
        return SecretNotFoundError(f"{ref}: not found ({code})")
    if code in ACCESS_DENIED:
        return SecretAccessDeniedError(f"{ref}: access denied ({code})")
    if code in UNAVAILABLE:
        return SecretBackendUnavailableError(f"{ref}: secrets manager unavailable ({code})")
    return SecretBackendError(f"{ref}: secrets manager error ({code})")


# Credentials come from the standard AWS chain (an instance role in AWS, AWS_* variables locally).
def aws_secrets_client() -> "SecretsManagerClient":
    return boto3.client("secretsmanager")
