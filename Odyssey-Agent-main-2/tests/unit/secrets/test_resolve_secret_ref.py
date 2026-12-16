import pytest
from urmp_contracts.errors import SecretBackendUnknownError, SecretNotFoundError, SecretRefError
from urmp_contracts.secret_ref import SecretRef
from urmp_secrets.env import EnvSecretBackend
from urmp_secrets.resolver import SecretBackend, resolve_secret_ref

pytestmark = pytest.mark.unit

FAKE_VALUE = "token-value-123"


def backends(environ: dict[str, str]) -> dict[str, SecretBackend]:
    return {"env": EnvSecretBackend(environ)}


def test_resolves_through_the_backend_named_in_the_ref() -> None:
    value = resolve_secret_ref(
        SecretRef.parse("secret://env/ADO_PAT"), backends({"ADO_PAT": FAKE_VALUE})
    )
    assert value.get_secret_value() == FAKE_VALUE


def test_resolved_value_is_masked_when_printed() -> None:
    value = resolve_secret_ref(
        SecretRef.parse("secret://env/ADO_PAT"), backends({"ADO_PAT": FAKE_VALUE})
    )
    assert FAKE_VALUE not in str(value)
    assert FAKE_VALUE not in repr(value)


def test_env_backend_repr_does_not_print_the_environment() -> None:
    assert FAKE_VALUE not in repr(EnvSecretBackend({"ADO_PAT": FAKE_VALUE}))


def test_unknown_backend_is_rejected() -> None:
    with pytest.raises(SecretBackendUnknownError, match="vault"):
        resolve_secret_ref(SecretRef.parse("secret://vault/urmp/pat"), backends({}))


@pytest.mark.parametrize("environ", [{}, {"ADO_PAT": ""}])
def test_env_backend_reports_missing_or_empty_variable_as_not_found(
    environ: dict[str, str],
) -> None:
    with pytest.raises(SecretNotFoundError, match="secret://env/ADO_PAT") as caught:
        resolve_secret_ref(SecretRef.parse("secret://env/ADO_PAT"), backends(environ))
    assert caught.value.retryable is False


@pytest.mark.parametrize("path", ["ado_pat", "URMP/ADO_PAT", "1PAT"])
def test_env_backend_rejects_paths_that_are_not_variable_names(path: str) -> None:
    with pytest.raises(SecretRefError):
        resolve_secret_ref(SecretRef.parse(f"secret://env/{path}"), backends({path: FAKE_VALUE}))
