from typing import Any

import pytest
from urmp_contracts.errors import ConfigError
from urmp_contracts.secret_ref import SecretRef
from urmp_secrets.aws_sm import AwsSecretsManagerBackend
from urmp_secrets.env import EnvSecretBackend
from urmp_secrets.resolver import secret_backends

pytestmark = pytest.mark.unit

# One builder for every service that resolves secrets (the gateway, the control worker): only
# the backends its refs name are made, so a local profile needs no AWS credentials.
ENV = SecretRef.parse("secret://env/URMP_PG_DSN")
AWS = SecretRef.parse("secret://aws-sm/urmp/pg-dsn")


def no_aws() -> Any:
    raise AssertionError("no aws-sm ref, so no client is made")


def test_env_refs_need_only_the_environment() -> None:
    backends = secret_backends([ENV], {"URMP_PG_DSN": "x"}, no_aws)
    assert set(backends) == {"env"}
    assert isinstance(backends["env"], EnvSecretBackend)


def test_one_aws_client_serves_every_aws_ref() -> None:
    made: list[object] = []

    def client() -> Any:
        made.append(object())
        return made[-1]

    other = SecretRef.parse("secret://aws-sm/urmp/signing-key")
    backends = secret_backends([ENV, AWS, other], {}, client)
    aws = backends["aws-sm"]
    assert isinstance(aws, AwsSecretsManagerBackend)
    assert (aws.client, len(made)) == (made[0], 1)


def test_unknown_backend_is_refused() -> None:
    with pytest.raises(ConfigError, match="vault"):
        secret_backends([SecretRef.parse("secret://vault/urmp/key")], {}, no_aws)
