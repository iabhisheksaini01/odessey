from collections.abc import Iterator
from pathlib import Path

import pytest
from gateway_fakes import token
from gateway_stack import stack_environ, use_local_object_store, write_profile
from mcp_helpers import BASE, http
from object_store_helpers import s3_client, scratch_bucket
from postgres_helpers import scratch_database
from urmp_contracts.settings import load_settings
from urmp_contracts.skill_pack import load_skill_pack
from urmp_control.agents.context import agent_caller, compile_agent_context
from urmp_control.agents.entity import ENTITY_AGENT
from urmp_control.agents.prompts import get_prompt
from urmp_control.gateway_client import list_gateway_tools
from urmp_gateway.app import gateway_from_settings

pytestmark = pytest.mark.integration


@pytest.fixture
def dsn() -> Iterator[str]:
    with scratch_database() as conninfo:
        yield conninfo


@pytest.fixture
def bucket(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    use_local_object_store(monkeypatch)
    with scratch_bucket(s3_client()) as name:
        yield name


# Doc 10, 3.4 end to end: the agent's own token lists its tools from the gateway built from the
# profile, and the compiled context offers exactly the skill's read tools plus submit_result.
async def test_every_agent_skill_compiles_against_the_gateway(
    tmp_path: Path, dsn: str, bucket: str
) -> None:
    env = stack_environ(dsn)
    settings = load_settings(write_profile(tmp_path / "profile.yaml", bucket), env)
    pack = load_skill_pack(settings.skills.path)
    prompt = get_prompt(pack, ENTITY_AGENT)
    skills = [s for s in pack.skills.values() if s.front_matter.canonical]
    assert skills
    async with gateway_from_settings(settings, env) as gw:
        for skill in skills:
            caller = agent_caller(prompt, skill, run_id="run_0007", tenant=settings.tenant)
            headers = {"Authorization": f"Bearer {token(caller)}"}
            async with http(gw, headers) as client:
                listed = await list_gateway_tools(client, f"{BASE}/mcp")
            ctx = compile_agent_context(
                prompt, skill, listed, run_id="run_0007", tenant=settings.tenant
            )
            grants = skill.tools.read_grants() if skill.tools is not None else {}
            assert {ctx.gateway_tool(t.name) for t in ctx.tools[:-1]} == set(grants), skill.ref
            assert ctx.caller == caller
