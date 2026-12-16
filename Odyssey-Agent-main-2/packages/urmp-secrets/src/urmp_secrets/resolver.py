from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Protocol

from pydantic import SecretStr
from urmp_contracts.errors import SecretBackendUnknownError
from urmp_contracts.secret_ref import SecretRef

from urmp_secrets.aws_sm import AwsSecretsManagerBackend
from urmp_secrets.env import EnvSecretBackend

if TYPE_CHECKING:
    from mypy_boto3_secretsmanager import SecretsManagerClient


class SecretBackend(Protocol):
    def fetch(self, ref: SecretRef) -> str: ...


def resolve_secret_ref(ref: SecretRef, backends: Mapping[str, SecretBackend]) -> SecretStr:
    backend = backends.get(ref.backend)
    if backend is None:
        raise SecretBackendUnknownError(f"{ref}: no secret backend named {ref.backend!r}")
    return SecretStr(backend.fetch(ref))


# Only the backends the refs name are built, so a local profile needs no AWS credentials, and an
# unknown backend stops startup rather than the first call that needs it.
def secret_backends(
    refs: Iterable[SecretRef],
    environ: Mapping[str, str],
    aws_secrets: Callable[[], "SecretsManagerClient"],
) -> dict[str, SecretBackend]:
    backends: dict[str, SecretBackend] = {"env": EnvSecretBackend(environ)}
    for ref in refs:
        if ref.backend == "aws-sm" and "aws-sm" not in backends:
            backends["aws-sm"] = AwsSecretsManagerBackend(aws_secrets())
        elif ref.backend not in backends:
            raise SecretBackendUnknownError(f"{ref}: no secret backend named {ref.backend!r}")
    return backends
