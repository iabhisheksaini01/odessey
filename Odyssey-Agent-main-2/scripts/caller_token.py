import argparse
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
    load_pem_private_key,
)
from pydantic import ValidationError
from urmp_contracts.envelopes import CallerContext, Role
from urmp_contracts.errors import describe_validation_error
from urmp_control.tokens import DEFAULT_TTL_SECONDS, issue_caller_token

KEY_FILE = "caller-token.key"
PUBLIC_FILE = "caller-token.pub"


# A local signing key for caller tokens. The gateway gets the public half through
# gateway.caller_token_public_key_ref; the private half stays outside the repo.
def keygen(out: Path) -> int:
    key_path, public_path = out / KEY_FILE, out / PUBLIC_FILE
    if key_path.exists() or public_path.exists():
        print(f"{out} already holds a caller token key; not overwriting it", file=sys.stderr)
        return 1
    key = ec.generate_private_key(ec.SECP256R1())
    out.mkdir(parents=True, exist_ok=True)
    private = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    descriptor = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(private)
    public_path.write_bytes(
        key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    )
    print(f"wrote {key_path} and {public_path}", file=sys.stderr)
    return 0


# Issues a token with the control plane's own issuer, for an operator or a local client.
def issue(key_path: Path, tenant: str, principal: str, run_id: str, ttl: int) -> int:
    key = load_pem_private_key(key_path.read_bytes(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        print(f"{key_path} is not an EC private key", file=sys.stderr)
        return 1
    try:
        caller = CallerContext(run_id=run_id, tenant=tenant, principal=principal, role=Role.READ)
    except ValidationError as error:
        print(f"invalid caller: {describe_validation_error(error)}", file=sys.stderr)
        return 1
    print(issue_caller_token(caller, key, now=datetime.now(UTC), ttl_seconds=ttl))
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Local caller tokens for the gateway.")
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("keygen", help="write a P-256 key pair")
    make.add_argument("--out", type=Path, required=True)
    mint = commands.add_parser("issue", help="print a read token")
    mint.add_argument("--key", type=Path, required=True)
    mint.add_argument("--tenant", required=True)
    mint.add_argument("--principal", default="service:operator")
    mint.add_argument("--run-id", default="run_local")
    mint.add_argument("--ttl", type=int, default=DEFAULT_TTL_SECONDS)
    args = parser.parse_args(argv)
    if args.command == "keygen":
        return keygen(args.out)
    return issue(args.key, args.tenant, args.principal, args.run_id, args.ttl)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
