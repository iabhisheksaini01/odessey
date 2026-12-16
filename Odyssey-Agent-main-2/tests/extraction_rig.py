from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from ado_replay import AdoReplay, Route, ado_client, fixture
from gateway_fakes import gateway, token
from mapping_harness import PACK_VERSION, SKILLS_DIR
from mcp_helpers import BASE, http
from urmp_contracts.skill_pack import MAPPINGS_DIR, load_skill_pack
from urmp_contracts.skills import Skill
from urmp_control.agents.context import agent_caller
from urmp_control.agents.entity import ENTITY_AGENT
from urmp_control.agents.prompts import get_prompt
from urmp_control.engines.mapping.dsl import MapFile, load_map_file
from urmp_control.gateway_client import GatewayTools
from urmp_gateway.toolboxes.ado import ADO_TOOLS

# The real gateway with the real ADO tools, serving responses recorded from the seeded org, and
# the real skill pack. Projects are read from the recordings, never named here.

PACK = load_skill_pack(SKILLS_DIR)
TENANT = "contoso-poc"
RUN = "run_0007"
URL = f"{BASE}/mcp"
PROMPT = get_prompt(PACK, ENTITY_AGENT)


# A source skill: the target provider has skills of the same entity names (ADR-055).
def pack_skill(entity: str) -> Skill:
    sources = (s for s in PACK.skills.values() if s.front_matter.extract_mode is not None)
    return next(s for s in sources if s.front_matter.entity == entity)


# A GitHub target skill's ref in the pack, whatever its version.
def target_ref(entity: str) -> str:
    targets = (s for s in PACK.skills.values() if s.front_matter.provider == "github")
    return next(s.ref for s in targets if s.front_matter.entity == entity)


REPO_SKILL = pack_skill("code.repo")
assert PACK.version == PACK_VERSION


def records_map(skill: Skill) -> MapFile:
    assert skill.extractor is not None
    return load_map_file(PACK.root / MAPPINGS_DIR / skill.extractor.records.map)


def recorded_project(name: str) -> str:
    project: str = fixture(name)["request"]["path"].split("/")[1]
    return project


def routes(*names: str) -> dict[str, Route]:
    return {fixture(name)["request"]["path"]: name for name in names}


# The repo skill's Payments recordings: the list, the wikis and each readable repository's
# .gitattributes (ADR-070).
REPO_RECORDINGS = ("list_repos", "list_wikis", "lfs.payments-api", "lfs.payments-worker",
                   "lfs.payments-wiki")  # fmt: skip


def recorded_items(name: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = fixture(name)["body"]["value"]
    return items


@asynccontextmanager
async def gateway_tools(
    replay: AdoReplay, skill: Skill = REPO_SKILL
) -> AsyncIterator[GatewayTools]:
    assert skill.tools is not None
    gw = gateway(
        specs=ADO_TOOLS,
        clients={"ado": ado_client(replay)},
        skill_tools={skill.ref: skill.tools.read_grants()},
    )
    caller = agent_caller(PROMPT, skill, run_id=RUN, tenant=TENANT)
    async with http(gw, {"Authorization": f"Bearer {token(caller)}"}) as client:
        yield GatewayTools(client, URL)
