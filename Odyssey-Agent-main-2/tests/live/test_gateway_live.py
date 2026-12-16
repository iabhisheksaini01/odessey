import json
import os
from pathlib import Path
from typing import Any

import pytest
from gateway_fakes import token
from gateway_stack import SERVICE, stack_environ, use_local_object_store, write_profile
from mcp_helpers import connected
from object_store_helpers import s3_client, scratch_bucket
from postgres_helpers import scratch_database
from psycopg_pool import AsyncConnectionPool
from record_ado_fixtures import read_env
from urmp_contracts.settings import load_settings
from urmp_gateway.app import gateway_from_settings
from urmp_gateway.storage.ledger import PostgresLedger

# The whole gateway, built from a profile as `urmp-gateway serve` builds it, against the local
# stack and the seeded ADO org, called through MCP. Nothing is replayed.
ENV_FILE = os.environ.get("URMP_LIVE_ADO_ENV", "")
GOLDEN_FILE = os.environ.get("URMP_LIVE_GOLDEN", "")
pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not (ENV_FILE and GOLDEN_FILE), reason="set URMP_LIVE_ADO_ENV and URMP_LIVE_GOLDEN"
    ),
]


async def test_mcp_call_reads_the_seeded_org_and_is_ledgered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = read_env(Path(ENV_FILE))
    org = seed["ORG_NAME"]
    golden: dict[str, Any] = json.loads(Path(GOLDEN_FILE).read_text("utf-8"))["projects"]

    def seeded_org(raw: dict[str, Any]) -> None:
        raw["source"]["org_url"] = f"https://dev.azure.com/{org}"
        raw["gateway"]["allowed_scopes"]["ado_orgs"] = [org]

    use_local_object_store(monkeypatch)
    with scratch_database() as dsn, scratch_bucket(s3_client()) as bucket:
        env = {**stack_environ(dsn), "URMP_ADO_PAT": seed["AZURE_DEVOPS_EXT_PAT"]}
        settings = load_settings(write_profile(tmp_path / "p.yaml", bucket, seeded_org), env)
        async with (
            gateway_from_settings(settings, env) as gw,
            connected(gw, token(SERVICE)) as session,
        ):
            projects = await session.call_tool("ado.core.list_projects", {})
            first = sorted(golden)[0]
            repos = await session.call_tool("ado.git.list_repos", {"project": first})
        async with AsyncConnectionPool(dsn) as pool:
            rows = await PostgresLedger(pool).read()
    assert not projects.is_error
    names = sorted(p["name"] for p in projects.structured_content["data"]["items"])
    assert names == sorted(golden)
    listed = {r["name"] for r in repos.structured_content["data"]["items"]}
    assert {r["name"] for r in golden[first]["repos"]} <= listed
    assert [(r.entry.tool, r.entry.outcome) for r in rows] == [
        ("ado.core.list_projects", "ok"),
        ("ado.git.list_repos", "ok"),
    ]
