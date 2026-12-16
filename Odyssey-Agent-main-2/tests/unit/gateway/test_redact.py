import pytest
from pydantic import JsonValue
from urmp_contracts.envelopes import ToolError, ToolErrorCode
from urmp_gateway.pipeline.redact import redact_error, redact_json, redact_text

pytestmark = pytest.mark.unit

GITHUB_CLASSIC = "ghp_" + "A1b2" * 9
GITHUB_APP = "ghs_" + "Z9y8" * 9
GITHUB_FINE = "github_pat_" + "11ABCDEFG0" * 3 + "_" + "x" * 59
ADO_LEGACY = "abcdefghijklmnopqrstuvwxyz234567" + "abcdefghijklmnopqrst"
ADO_CURRENT = "Ab3" * 25 + "x" + "AZDO" + "Q7r2"
AWS_KEY = "AKIA" + "ABCDEFGHIJ234567"
JWT = "eyJhbGciOiJFUzI1NiJ9." + "eyJzdWIiOiJ3b3JrZXIifQ." + "c2lnbmF0dXJlLXBhcnQ"
PRIVATE_KEY = (
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\nq83uw\n-----END RSA PRIVATE KEY-----"
)


@pytest.mark.parametrize(
    ("secret", "marker"),
    [
        (GITHUB_CLASSIC, "[redacted:github-token]"),
        (GITHUB_APP, "[redacted:github-token]"),
        (GITHUB_FINE, "[redacted:github-token]"),
        (ADO_LEGACY, "[redacted:ado-pat]"),
        (ADO_CURRENT, "[redacted:ado-pat]"),
        (AWS_KEY, "[redacted:aws-key]"),
        (JWT, "[redacted:jwt]"),
        (PRIVATE_KEY, "[redacted:private-key]"),
    ],
)
def test_token_shaped_secrets_are_masked(secret: str, marker: str) -> None:
    assert redact_text(f"token {secret} here") == f"token {marker} here"


def test_private_key_without_an_end_line_is_masked_to_the_end() -> None:
    text = "key:\n-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXk\nmore"
    assert redact_text(text) == "key:\n[redacted:private-key]"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Server=db;User Id=app;Password=hunter2;",
            "Server=db;User Id=app;Password=[redacted:secret];",
        ),
        (
            "DefaultEndpointsProtocol=https;AccountName=x;AccountKey=bXlrZXk=;",
            "DefaultEndpointsProtocol=https;AccountName=x;AccountKey=[redacted:secret];",
        ),
        (
            "Endpoint=sb://x/;SharedAccessKey=abc+/=",
            "Endpoint=sb://x/;SharedAccessKey=[redacted:secret]",
        ),
        ("pwd = 'quoted value'", "pwd = [redacted:secret]"),
        ('client_secret: "s3cr3t"', "client_secret: [redacted:secret]"),
        ("export DB_PASSWORD=hunter2", "export DB_PASSWORD=[redacted:secret]"),
    ],
)
def test_connection_string_values_are_masked(text: str, expected: str) -> None:
    assert redact_text(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "password=$(dbPassword)",
        "Password=${{ secrets.DB_PASSWORD }}",
        "isSecret: true",
        "secrets: inherit",
        "https://$(user):$(token)@dev.azure.com/contoso",
    ],
)
def test_variable_references_and_flags_are_kept(text: str) -> None:
    assert redact_text(text) == text


def test_url_credentials_are_masked_but_the_user_is_kept() -> None:
    text = "git clone https://build:hunter2@dev.azure.com/contoso/_git/x"
    assert redact_text(text) == (
        "git clone https://build:[redacted:secret]@dev.azure.com/contoso/_git/x"
    )


def test_authorization_header_values_are_masked() -> None:
    text = "Authorization: Basic OnRva2VuLXZhbHVlLWhlcmU="
    assert redact_text(text) == "Authorization: Basic [redacted:secret]"


def test_bearer_token_is_masked() -> None:
    assert redact_text("curl -H 'Bearer abcdefghijklmnop1234'") == (
        "curl -H 'Bearer [redacted:secret]'"
    )


@pytest.mark.parametrize(
    "text",
    [
        "fix build for payments-api",
        "commit 3f786850e387550fdab836ed7e6dc881de23001b",
        "sha256:" + "ab" * 32,
        "https://dev.azure.com/contoso/Payments/_git/payments-api",
        "basic authentication is disabled",
        "",
    ],
)
def test_ordinary_text_is_unchanged(text: str) -> None:
    assert redact_text(text) == text


def test_redaction_is_idempotent() -> None:
    text = f"Password={GITHUB_CLASSIC}; url=https://u:{ADO_LEGACY}@x.example.invalid"
    once = redact_text(text)
    assert redact_text(once) == once
    assert GITHUB_CLASSIC not in once
    assert ADO_LEGACY not in once


def test_json_strings_are_masked_at_any_depth() -> None:
    value: JsonValue = {"a": [1, True, None, {"b": f"pat {GITHUB_CLASSIC}"}], "c": 2.5}
    masked = {"a": [1, True, None, {"b": "pat [redacted:github-token]"}], "c": 2.5}
    assert redact_json(value) == masked


def test_json_keys_are_left_alone() -> None:
    assert redact_json({"password": "x"}) == {"password": "x"}


def test_error_message_is_masked() -> None:
    error = ToolError(code=ToolErrorCode.PROVIDER_REJECTED, message=f"bad {GITHUB_APP}")
    redacted = redact_error(error)
    assert redacted.message == "bad [redacted:github-token]"
    assert redacted.code is ToolErrorCode.PROVIDER_REJECTED


def test_clean_error_is_returned_unchanged() -> None:
    error = ToolError(code=ToolErrorCode.NOT_FOUND, message="no such repo")
    assert redact_error(error) is error


# A secret ref names where a secret is kept (ADR-076); the value next to a "secret:" key is
# still masked.
@pytest.mark.parametrize(
    "ref", ["secret://aws-sm/urmp/t/webhook/o/r/ab12", "secret://file/urmp/t/webhook/o/_org/cd"]
)
def test_a_secret_ref_is_kept(ref: str) -> None:
    assert redact_text(ref) == ref
    assert redact_json({"secret": ref}) == {"secret": ref}


def test_a_secret_value_after_a_secret_key_is_still_masked() -> None:
    assert redact_text("secret: hunter2-value") == "secret: [redacted:secret]"
    assert redact_text("secret=/x/y") == "secret=[redacted:secret]"
