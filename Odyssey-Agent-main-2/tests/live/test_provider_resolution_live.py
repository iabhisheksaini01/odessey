import os
from pathlib import Path
from typing import Any

import pytest
from gateway_fakes import token
from gateway_stack import (
    GITHUB_ENV_FILE,
    SERVICE,
    github_target,
    stack_environ,
    target_org,
    use_local_object_store,
    write_profile,
)
from mcp_helpers import connected
from object_store_helpers import s3_client, scratch_bucket
from postgres_helpers import scratch_database
from psycopg_pool import AsyncConnectionPool
from record_ado_fixtures import read_env
from repo_layout import SKILLS_DIR
from urmp_contracts.providers import REGIONS_FILE, load_ado_regions
from urmp_contracts.settings import load_settings
from urmp_control.engines.providers import SCALE_UNIT
from urmp_gateway.app import gateway_from_settings
from urmp_gateway.storage.ledger import PostgresLedger

# The probes of provider resolution (doc 10, 6.1; ADR-040) against the seeded ADO org and the
# POC GitHub org, through the whole gateway built from a profile. GET only.
ADO_ENV_FILE = os.environ.get("URMP_LIVE_ADO_ENV", "")
pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not (ADO_ENV_FILE and GITHUB_ENV_FILE),
        reason="set URMP_LIVE_ADO_ENV and URMP_LIVE_GITHUB_ENV",
    ),
]


def data(result: Any) -> dict[str, Any]:
    assert not result.is_error, result.structured_content
    found: dict[str, Any] = result.structured_content["data"]
    return found


async def test_probes_read_the_seeded_org_and_the_target_org(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = read_env(Path(ADO_ENV_FILE))
    org = seed["ORG_NAME"]
    github_org, github_env = github_target(Path(GITHUB_ENV_FILE))

    def live_orgs(raw: dict[str, Any]) -> None:
        raw["source"]["org_url"] = f"https://dev.azure.com/{org}"
        raw["gateway"]["allowed_scopes"]["ado_orgs"] = [org]
        target_org(raw, github_org)

    use_local_object_store(monkeypatch)
    with scratch_database() as dsn, scratch_bucket(s3_client()) as bucket:
        env = {**stack_environ(dsn), "URMP_ADO_PAT": seed["AZURE_DEVOPS_EXT_PAT"], **github_env}
        settings = load_settings(write_profile(tmp_path / "p.yaml", bucket, live_orgs), env)
        async with (
            gateway_from_settings(settings, env) as gw,
            connected(gw, token(SERVICE)) as session,
        ):
            region = data(await session.call_tool("ado.core.get_org_region", {}))
            meta = data(await session.call_tool("github.meta.get", {}))
            target = data(await session.call_tool("github.orgs.get", {"org": github_org}))
        async with AsyncConnectionPool(dsn) as pool:
            rows = await PostgresLedger(pool).read()
    assert region["deployment_type"] == "hosted"
    assert region["tenant_id"] is not None
    scale_unit = SCALE_UNIT.match(region["scale_unit"])
    assert scale_unit is not None, "the scale unit does not have the observed shape"
    codes = load_ado_regions(SKILLS_DIR / REGIONS_FILE).scale_unit_codes
    assert scale_unit["code"] in codes, "the seeded org's scale unit code is not in the table"
    assert meta == {"installed_version": None}
    assert (target["login"].casefold(), target["plan"]) == (github_org.casefold(), "enterprise")
    assert [(r.entry.tool, r.entry.outcome) for r in rows] == [
        ("ado.core.get_org_region", "ok"),
        ("github.meta.get", "ok"),
        ("github.orgs.get", "ok"),
    ]
