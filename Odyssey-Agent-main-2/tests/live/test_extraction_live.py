import json
import os
from pathlib import Path
from typing import Any

import pytest
from extraction_rig import PACK, PROMPT, REPO_SKILL, RUN, URL, records_map
from gateway_fakes import token
from gateway_stack import stack_environ, use_local_object_store, write_profile
from mcp_helpers import http
from object_store_helpers import s3_client, scratch_bucket
from postgres_helpers import scratch_database
from record_ado_fixtures import read_env
from urmp_contracts.canonical.code import Repository
from urmp_contracts.settings import load_settings
from urmp_contracts.skills import SkillOutput
from urmp_control.agents.context import agent_caller
from urmp_control.extraction import extract_with_skill
from urmp_control.gateway_client import GatewayTools
from urmp_gateway.app import gateway_from_settings

# The repo skill's extractor against the seeded org, through the whole gateway built from a
# profile, with an agent token for the skill. Only GETs reach ADO. Compared with the golden
# inventory, which is read at run time and never copied.
ENV_FILE = os.environ.get("URMP_LIVE_ADO_ENV", "")
GOLDEN_FILE = os.environ.get("URMP_LIVE_GOLDEN", "")
pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not (ENV_FILE and GOLDEN_FILE), reason="set URMP_LIVE_ADO_ENV and URMP_LIVE_GOLDEN"
    ),
]


async def test_repo_extractor_finds_every_seeded_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = read_env(Path(ENV_FILE))
    org = seed["ORG_NAME"]
    golden: dict[str, Any] = json.loads(Path(GOLDEN_FILE).read_text("utf-8"))["projects"]

    def seeded_org(raw: dict[str, Any]) -> None:
        raw["source"]["org_url"] = f"https://dev.azure.com/{org}"
        raw["gateway"]["allowed_scopes"]["ado_orgs"] = [org]

    use_local_object_store(monkeypatch)
    found: dict[str, list[Repository]] = {}
    with scratch_database() as dsn, scratch_bucket(s3_client()) as bucket:
        env = {**stack_environ(dsn), "URMP_ADO_PAT": seed["AZURE_DEVOPS_EXT_PAT"]}
        settings = load_settings(write_profile(tmp_path / "p.yaml", bucket, seeded_org), env)
        caller = agent_caller(PROMPT, REPO_SKILL, run_id=RUN, tenant=settings.tenant)
        async with (
            gateway_from_settings(settings, env) as gw,
            http(gw, {"Authorization": f"Bearer {token(caller)}"}) as client,
        ):
            tools = GatewayTools(client, URL)
            for project in sorted(golden):
                output = await extract_with_skill(
                    REPO_SKILL,
                    records_map(REPO_SKILL),
                    {"project": project},
                    tools,
                    tenant=settings.tenant,
                    pack_version=PACK.version,
                )
                assert isinstance(output, SkillOutput)
                found[project] = [r for r in output.records if isinstance(r, Repository)]
    for project, data in golden.items():
        names = {r.name for r in found[project]}
        assert {r["name"] for r in data["repos"]} <= names, project
        assert {r.project for r in found[project]} == {project}
    assert len({r.id for records in found.values() for r in records}) == sum(
        len(records) for records in found.values()
    )
