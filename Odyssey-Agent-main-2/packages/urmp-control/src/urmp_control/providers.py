from urmp_contracts.envelopes import CallerContext, Role
from urmp_contracts.skill_pack import SkillPack
from urmp_contracts.tools.ado import OrgRegion, TokenScopes
from urmp_contracts.tools.github import GitHubMeta, Organization

from urmp_control.engines.providers import ProviderProbes
from urmp_control.gateway_client import ToolCaller
from urmp_control.reads import read_data

# The probes of provider resolution (doc 10, 6.1; ADR-040). They run before any agent, as a
# service caller that holds read tools only and no skill.
RESOLVER = "service:resolver"
SOURCE_REGION = "ado.core.get_org_region"
TARGET_META = "github.meta.get"
TARGET_ORG = "github.orgs.get"
SCOPE_CHECK = "ado.core.check_token_scopes"


def resolver_caller(tenant: str, run_id: str) -> CallerContext:
    return CallerContext(
        run_id=run_id,
        tenant=tenant,
        principal=RESOLVER,
        role=Role.READ,
        skill=None,
        tool_allowlist_hash=None,
    )


async def probe_providers(tools: ToolCaller, target_org: str) -> ProviderProbes:
    return ProviderProbes(
        region=await read_data(tools, SOURCE_REGION, {}, OrgRegion),
        meta=await read_data(tools, TARGET_META, {}, GitHubMeta),
        org=await read_data(tools, TARGET_ORG, {"org": target_org}, Organization),
        scopes=await read_data(tools, SCOPE_CHECK, {}, TokenScopes),
    )


# The source read tools the pack's skills are granted, each with the entities that use it: what
# the token's scopes are checked against.
def source_tools(pack: SkillPack) -> dict[str, tuple[str, ...]]:
    found: dict[str, set[str]] = {}
    for skill in pack.skills.values():
        grants = (*skill.tools.read, *skill.tools.bulk) if skill.tools else ()
        for grant in grants:
            if grant.name.startswith("ado."):
                found.setdefault(grant.name, set()).add(skill.front_matter.entity)
    return {tool: tuple(sorted(entities)) for tool, entities in sorted(found.items())}
