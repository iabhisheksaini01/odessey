import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from extraction_rig import PACK, PROMPT, REPO_SKILL, RUN, URL, records_map
from gateway_fakes import token
from gateway_stack import EXAMPLE, stack_environ, use_local_object_store, write_profile
from langgraph.checkpoint.memory import InMemorySaver
from llm_fakes import MemoryLlmCallStore
from mcp_helpers import http
from object_store_helpers import s3_client, scratch_bucket
from postgres_helpers import scratch_database
from record_ado_fixtures import read_env
from urmp_contracts.settings import load_settings
from urmp_contracts.skills import SkillOutput
from urmp_control.agents.context import agent_caller, compile_agent_context
from urmp_control.agents.entity import ENTITY_AGENT, entity_agent_spec
from urmp_control.agents.template import AgentRun, build_agent_graph, checkpoint_serializer
from urmp_control.extraction import extract_with_skill
from urmp_control.gateway_client import GatewayTools, list_gateway_tools
from urmp_control.llm.providers import llm_gateway_from_settings
from urmp_control.llm.types import CallContext
from urmp_gateway.app import gateway_from_settings
from urmp_secrets.env import EnvSecretBackend

# The entity agent with the profile's real model (Gemini) on the seeded org, through the whole
# gateway: the agent must read with its tools and submit the records the extractor finds.
ENV_FILE = os.environ.get("URMP_LIVE_ADO_ENV", "")
GOLDEN_FILE = os.environ.get("URMP_LIVE_GOLDEN", "")
pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not (ENV_FILE and GOLDEN_FILE and os.environ.get("GEMINI_API_KEY")),
        reason="set URMP_LIVE_ADO_ENV, URMP_LIVE_GOLDEN and GEMINI_API_KEY",
    ),
]


async def test_entity_agent_submits_what_the_extractor_finds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = read_env(Path(ENV_FILE))
    org = seed["ORG_NAME"]
    golden: dict[str, Any] = json.loads(Path(GOLDEN_FILE).read_text("utf-8"))["projects"]
    project = sorted(golden)[0]

    def seeded_org(raw: dict[str, Any]) -> None:
        raw["source"]["org_url"] = f"https://dev.azure.com/{org}"
        raw["gateway"]["allowed_scopes"]["ado_orgs"] = [org]

    use_local_object_store(monkeypatch)
    llm_settings = load_settings(EXAMPLE, {}).llm
    backends = {"env": EnvSecretBackend(os.environ)}
    with scratch_database() as dsn, scratch_bucket(s3_client()) as bucket:
        env = {**stack_environ(dsn), "URMP_ADO_PAT": seed["AZURE_DEVOPS_EXT_PAT"]}
        settings = load_settings(write_profile(tmp_path / "p.yaml", bucket, seeded_org), env)
        caller = agent_caller(PROMPT, REPO_SKILL, run_id=RUN, tenant=settings.tenant)
        call = CallContext(
            tenant=settings.tenant,
            run_id=RUN,
            agent=ENTITY_AGENT,
            invocation_id="live-1",
            prompt_version=PROMPT.version,
        )
        spec = entity_agent_spec(
            REPO_SKILL, records_map(REPO_SKILL), tenant=settings.tenant, pack_version=PACK.version
        )
        async with (
            gateway_from_settings(settings, env) as gw,
            http(gw, {"Authorization": f"Bearer {token(caller)}"}) as client,
            httpx.AsyncClient(timeout=120) as llm_http,
        ):
            tools = GatewayTools(client, URL)
            listed = await list_gateway_tools(client, URL)
            ctx = compile_agent_context(
                PROMPT, REPO_SKILL, listed, run_id=RUN, tenant=settings.tenant
            )
            llm = llm_gateway_from_settings(llm_settings, llm_http, backends, MemoryLlmCallStore())
            run = AgentRun(ctx=ctx, llm=llm, tools=tools, call=call, limits=settings.agents)
            graph = build_agent_graph(spec, InMemorySaver(serde=checkpoint_serializer()))
            result = await graph.run(run, {"skill": REPO_SKILL.ref, "scope": {"project": project}})
            expected = await extract_with_skill(
                REPO_SKILL,
                records_map(REPO_SKILL),
                {"project": project},
                tools,
                tenant=settings.tenant,
                pack_version=PACK.version,
            )
    assert (result.source, result.fallback_reason) == ("agent", None)
    assert isinstance(result.output, SkillOutput)
    assert isinstance(expected, SkillOutput)
    assert sorted(result.output.records, key=lambda r: r.id) == sorted(
        expected.records, key=lambda r: r.id
    )
