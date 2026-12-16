import asyncio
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

# The topology evidence tools (doc 10, 6.2; ADR-041) through the whole gateway against the
# seeded org, compared with the golden inventory, which is read at run time and never copied.
# Every call is a GET; the ledger shows each one.
ENV_FILE = os.environ.get("URMP_LIVE_ADO_ENV", "")
GOLDEN_FILE = os.environ.get("URMP_LIVE_GOLDEN", "")
MAX_WAITS = 600
pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not (ENV_FILE and GOLDEN_FILE), reason="set URMP_LIVE_ADO_ENV and URMP_LIVE_GOLDEN"
    ),
]


# A caller waits out the gateway's Retry-After, as an activity retry does: the ADO budget is
# shared with every other live test through the stack's Redis (ADR-023).
async def call(session: Any, tool: str, args: dict[str, str]) -> dict[str, Any]:
    for _ in range(MAX_WAITS):
        result = await session.call_tool(tool, args)
        body: dict[str, Any] = result.structured_content
        error = body.get("error") or {}
        if error.get("code") != "RATE_LIMITED":
            break
        await asyncio.sleep(float(error.get("retry_after_seconds") or 1))
    assert not result.is_error, result.content
    assert body["status"] == "ok", body
    found: dict[str, Any] = body["data"]
    return found


async def test_the_topology_tools_read_what_the_seed_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = read_env(Path(ENV_FILE))
    org = seed["ORG_NAME"]
    golden: dict[str, Any] = json.loads(Path(GOLDEN_FILE).read_text("utf-8"))["projects"]

    def seeded_org(raw: dict[str, Any]) -> None:
        raw["source"]["org_url"] = f"https://dev.azure.com/{org}"
        raw["gateway"]["allowed_scopes"]["ado_orgs"] = [org]

    use_local_object_store(monkeypatch)
    read: dict[str, dict[str, Any]] = {}
    with scratch_database() as dsn, scratch_bucket(s3_client()) as bucket:
        env = {**stack_environ(dsn), "URMP_ADO_PAT": seed["AZURE_DEVOPS_EXT_PAT"]}
        settings = load_settings(write_profile(tmp_path / "p.yaml", bucket, seeded_org), env)
        async with (
            gateway_from_settings(settings, env) as gw,
            connected(gw, token(SERVICE)) as session,
        ):
            for project in golden:
                args = {"project": project}
                found: dict[str, Any] = {
                    "memberships": await call(session, "ado.graph.list_memberships", args),
                    "pipelines": await call(session, "ado.pipelines.list_resources", args),
                    "work_items": await call(session, "ado.wit.count_work_items", args),
                    "submodules": [],
                }
                repos = (await call(session, "ado.git.list_repos", args))["items"]
                for repo in repos:
                    if repo["is_disabled"] or repo["default_branch"] is None:
                        continue
                    listed = await call(
                        session, "ado.git.list_submodules", {**args, "repository": repo["name"]}
                    )
                    found["submodules"] += listed["items"]
                read[project] = found
        async with AsyncConnectionPool(dsn) as pool:
            rows = await PostgresLedger(pool).read()
    for project, expected in golden.items():
        found = read[project]
        assert found["work_items"]["count"] == expected["work_items"], project
        pipelines = {p["name"]: p for p in found["pipelines"]["items"]}
        assert set(expected["pipelines"]) <= set(pipelines), project
        assert all(p["problem"] is None for p in pipelines.values()), project
        # A group the project's scope lists may be the org's, named [org]\name.
        groups = {g["principal_name"].split("\\", 1)[-1] for g in found["memberships"]["items"]}
        assert set(expected["groups"]) <= groups, project
        for submodule in found["submodules"]:
            if submodule["organization"] == org:
                assert submodule["project"] in golden, submodule
    assert {row.entry.outcome for row in rows} <= {"ok", "error:RATE_LIMITED"}
    assert {row.entry.dry_run for row in rows} == {False}
