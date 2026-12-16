import pytest
from urmp_contracts.errors import SecretRefError
from urmp_contracts.secret_ref import SecretRef

pytestmark = pytest.mark.unit


def test_parse_splits_backend_and_path() -> None:
    ref = SecretRef.parse("secret://aws-sm/urmp/poc/ado-pat")
    assert (ref.backend, ref.path) == ("aws-sm", "urmp/poc/ado-pat")


def test_string_form_round_trips() -> None:
    raw = "secret://env/URMP_ADO_PAT"
    assert str(SecretRef.parse(raw)) == raw


@pytest.mark.parametrize(
    "raw",
    [
        "aws-sm/urmp/poc/ado-pat",
        "https://aws-sm/urmp",
        "secret://aws-sm",
        "secret://aws-sm/",
        "secret://AWS-SM/urmp",
        "secret://aws-sm/urmp//pat",
        "secret://aws-sm/urmp/../other",
        "secret://aws-sm/./urmp",
        "secret://aws-sm/urmp/pat ",
        "secret://aws-sm/urmp/pat?version=1",
    ],
)
def test_malformed_refs_are_rejected(raw: str) -> None:
    with pytest.raises(SecretRefError):
        SecretRef.parse(raw)


def test_error_for_malformed_ref_is_not_retryable() -> None:
    with pytest.raises(SecretRefError) as caught:
        SecretRef.parse("not-a-ref")
    assert caught.value.code == "SECRET_REF_INVALID"
    assert caught.value.retryable is False
