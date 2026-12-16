import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from gateway_fakes import SIGNING_KEY, caller
from local_stack import ENV_FILE, read_env_file
from record_ado_fixtures import read_env
from repo_layout import REPO_ROOT

# Running the whole gateway from a profile against the local stack (deploy/local).

EXAMPLE = REPO_ROOT / "config" / "profiles" / "example.yaml"
# The POC target org's KEY=VALUE file (org, App id, path of the App's private key), kept outside
# the repo like the ADO one. The key is read into the gateway's environment and nowhere else.
GITHUB_ENV_FILE = os.environ.get("URMP_LIVE_GITHUB_ENV", "")
SERVICE = caller(principal="service:discovery", skill=None, tool_allowlist_hash=None)
PUBLIC_PEM = (
    SIGNING_KEY.public_key()
    .public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    .decode("ascii")
)


# The gateway takes S3 credentials from the standard AWS chain, as it does in AWS.
def use_local_object_store(monkeypatch: pytest.MonkeyPatch) -> None:
    stack = read_env_file(ENV_FILE)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", stack["OBJECT_STORE_ACCESS_KEY"])
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", stack["OBJECT_STORE_SECRET_KEY"])
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")


def stack_environ(dsn: str) -> dict[str, str]:
    redis_password = read_env_file(ENV_FILE)["REDIS_PASSWORD"]
    return {
        "URMP_PG_DSN": dsn,
        "URMP_REDIS_URL": f"redis://:{redis_password}@127.0.0.1:6379/0",
        "URMP_CALLER_TOKEN_PUBLIC_KEY": PUBLIC_PEM,
    }


def write_profile(
    path: Path, bucket: str, change: Callable[[dict[str, Any]], None] | None = None
) -> Path:
    raw: dict[str, Any] = yaml.safe_load(EXAMPLE.read_text("utf-8"))
    raw["storage"]["s3_bucket"] = bucket
    if change is not None:
        change(raw)
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return path


def github_target(path: Path) -> tuple[str, dict[str, str]]:
    target = read_env(path)
    key = Path(target["GITHUB_APP_KEY_FILE"]).expanduser().read_text("utf-8")
    return target["GITHUB_ORG"], {
        "URMP_GH_APP_ID": target["GITHUB_APP_ID"],
        "URMP_GH_APP_PRIVATE_KEY": key,
    }


# The sandbox org is optional in the GitHub env file (GITHUB_SANDBOX_ORG); left out, the
# foundation check reports it missing.
def github_sandbox(path: Path) -> str | None:
    return read_env(path).get("GITHUB_SANDBOX_ORG") or None


def target_org(raw: dict[str, Any], org: str, sandbox: str | None = None) -> None:
    raw["target"]["org"] = org
    raw["target"]["sandbox_org"] = sandbox
    raw["gateway"]["allowed_scopes"]["github_orgs"] = [org, *([sandbox] if sandbox else [])]
