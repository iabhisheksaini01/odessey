import stat
from pathlib import Path

import pytest
from caller_token import main
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from urmp_gateway.app import load_caller_token_key
from urmp_gateway.pipeline.authn import CallerTokenVerifier

pytestmark = pytest.mark.unit


def keygen(tmp_path: Path) -> tuple[Path, Path]:
    assert main(["keygen", "--out", str(tmp_path)]) == 0
    return tmp_path / "caller-token.key", tmp_path / "caller-token.pub"


def test_keygen_writes_a_private_key_only_the_owner_can_read(tmp_path: Path) -> None:
    key, pub = keygen(tmp_path)
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    assert load_caller_token_key(pub.read_text("ascii"))


def test_keygen_never_overwrites_a_key(tmp_path: Path) -> None:
    key, _ = keygen(tmp_path)
    before = key.read_bytes()
    assert main(["keygen", "--out", str(tmp_path)]) == 1
    assert key.read_bytes() == before


def test_issued_token_is_accepted_by_the_gateway_verifier(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    key, pub = keygen(tmp_path)
    capsys.readouterr()
    args = ["issue", "--key", str(key), "--tenant", "contoso-poc", "--principal", "service:dev"]
    assert main(args) == 0
    issued = capsys.readouterr().out.strip()
    verifier = CallerTokenVerifier(load_caller_token_key(pub.read_text("ascii")))
    caller = verifier.verify(issued)
    assert (caller.tenant, caller.principal, caller.role) == ("contoso-poc", "service:dev", "read")


def test_caller_that_is_not_valid_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    key, _ = keygen(tmp_path)
    args = ["issue", "--key", str(key), "--tenant", "contoso-poc", "--principal", "agent:x"]
    assert main(args) == 1
    assert "skill" in capsys.readouterr().err


def test_public_key_file_is_a_pem_public_key(tmp_path: Path) -> None:
    _, pub = keygen(tmp_path)
    assert load_pem_public_key(pub.read_bytes())
