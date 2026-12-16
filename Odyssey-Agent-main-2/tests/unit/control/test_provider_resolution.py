from dataclasses import replace
from uuid import UUID

import pytest
from repo_layout import SKILLS_DIR
from urmp_contracts.discovery import ActivityTimeouts, RunInput
from urmp_contracts.human import RoleGrants
from urmp_contracts.providers import (
    REGIONS_FILE,
    AdoRegion,
    AdoRegions,
    ProviderResolution,
    load_ado_regions,
)
from urmp_contracts.skill_pack import load_skill_pack
from urmp_contracts.tools.ado import OrgRegion, TokenScopeArea, TokenScopes
from urmp_contracts.tools.github import GitHubMeta, Organization
from urmp_control.engines.providers import ProviderProbes, resolve_providers
from urmp_control.providers import source_tools

pytestmark = pytest.mark.unit

TENANT_ID = UUID("c388e54f-8659-592f-91b9-38b7ec96ed0e")
RUN = RunInput(
    tenant="contoso-poc",
    run_id="run_0007",
    scopes=({"project": "alpha"},),
    timeouts=ActivityTimeouts(attempt_seconds=60, total_seconds=120),
    started_by="user:starter-1",
    roles=RoleGrants(),
    reminder_seconds=3600,
)
SEEDED = ProviderProbes(
    region=OrgRegion(deployment_type="hosted", scale_unit="tfsprodcin2", tenant_id=TENANT_ID),
    meta=GitHubMeta(installed_version=None),
    org=Organization(id=1000001, login="contoso-target", plan="enterprise"),
)
REGIONS = load_ado_regions(SKILLS_DIR / REGIONS_FILE)
WITH_US = AdoRegions(
    scale_unit_codes={
        **REGIONS.scale_unit_codes,
        "eus": AdoRegion(region="East US", geography="United States"),
    }
)


def resolve(
    probes: ProviderProbes = SEEDED,
    *,
    emu: bool = False,
    regions: AdoRegions = REGIONS,
    needed: dict[str, tuple[str, ...]] | None = None,
) -> ProviderResolution:
    return resolve_providers(
        RUN,
        probes,
        source="azure-devops:contoso-source",
        target="github:contoso-target",
        regions=regions,
        target_emu=emu,
        needed_tools=needed or {},
    )


def with_scale_unit(scale_unit: str | None) -> ProviderProbes:
    return replace(SEEDED, region=SEEDED.region.model_copy(update={"scale_unit": scale_unit}))


def ids(probes: ProviderProbes = SEEDED, regions: AdoRegions = REGIONS) -> list[tuple[str, bool]]:
    return [(c.id, c.hard_stop) for c in resolve(probes, regions=regions).constraints]


def test_the_seeded_org_resolves_to_central_india_and_ghec() -> None:
    resolution = resolve()
    source, target = resolution.source, resolution.target
    assert (source.flavor, source.scale_unit, source.region, source.geography) == (
        "cloud", "tfsprodcin2", "Central India", "India",
    )  # fmt: skip
    assert source.tenant_id == TENANT_ID
    assert (target.flavor, target.org_id, target.plan, target.emu) == (
        "ghec", 1000001, "enterprise", False,
    )  # fmt: skip
    assert target.geography == "United States"
    assert (resolution.tenant, resolution.run_id) == ("contoso-poc", "run_0007")


def test_india_to_github_com_is_a_residency_hard_stop() -> None:
    assert ids() == [("residency-mismatch", True), ("identity-strategy", False)]
    stop = resolve().hard_stops()[0]
    assert "Central India" in stop.message
    assert "United States" in stop.message


def test_a_source_in_the_target_geography_has_no_residency_constraint() -> None:
    assert ids(with_scale_unit("tfsprodeus21"), regions=WITH_US) == [("identity-strategy", False)]


def test_a_non_emu_target_invites_and_links_members() -> None:
    info = resolve().constraints[-1]
    assert info.message.startswith("identity_strategy=invite_and_link")


def test_an_emu_target_provisions_members_from_the_identity_provider() -> None:
    resolution = resolve(emu=True)
    assert resolution.target.emu is True
    assert resolution.constraints[-1].message.startswith("identity_strategy=scim")


@pytest.mark.parametrize("scale_unit", ["tfsprodzzz1", "not-a-scale-unit", None])
def test_a_scale_unit_the_table_does_not_know_leaves_the_region_unknown(
    scale_unit: str | None,
) -> None:
    resolution = resolve(with_scale_unit(scale_unit))
    assert (resolution.source.region, resolution.source.geography) == (None, None)
    assert ids(with_scale_unit(scale_unit)) == [
        ("region-unknown", True),
        ("identity-strategy", False),
    ]


def test_ado_server_is_a_hard_stop() -> None:
    server = replace(
        SEEDED, region=SEEDED.region.model_copy(update={"deployment_type": "onPremises"})
    )
    assert resolve(server).source.flavor == "server"
    assert ("source-not-cloud", True) in ids(server)


def test_github_enterprise_server_is_a_hard_stop() -> None:
    ghes = replace(SEEDED, meta=GitHubMeta(installed_version="3.17.2"))
    assert resolve(ghes).target.flavor == "ghes"
    assert ("target-not-ghec", True) in ids(ghes)


@pytest.mark.parametrize("plan", ["team", "free", None])
def test_a_target_without_the_enterprise_plan_is_a_hard_stop(plan: str | None) -> None:
    other = replace(SEEDED, org=SEEDED.org.model_copy(update={"plan": plan}))
    assert resolve(other).target.flavor == "github"
    assert ("target-not-ghec", True) in ids(other)


def test_constraints_come_in_a_fixed_order() -> None:
    everything = ProviderProbes(
        region=OrgRegion(deployment_type="onPremises", scale_unit=None, tenant_id=None),
        meta=GitHubMeta(installed_version="3.17.2"),
        org=Organization(id=1, login="contoso-target", plan=None),
    )
    assert ids(everything) == [
        ("source-not-cloud", True),
        ("target-not-ghec", True),
        ("region-unknown", True),
        ("identity-strategy", False),
    ]


# The source token's scopes (doc 10, 6.1): a scope the run's skills need and the token lacks is
# a hard stop, named in the words of the PAT screen, with the entities it leaves unread.
def scopes(**granted: bool | None) -> TokenScopes:
    tools = {"graph": ("ado.graph.list_users", "ado.graph.list_groups"),
             "wiki": ("ado.wiki.list_wikis",), "code": ("ado.git.list_repos",),
             "build": ("ado.build.list_definitions",)}  # fmt: skip
    names = {"graph": "Graph (Read)", "wiki": "Wiki (Read)", "code": "Code (Read)",
             "build": "Build (Read)"}  # fmt: skip
    return TokenScopes(areas=tuple(
        TokenScopeArea(area=area, scope=names[area], tools=tools[area],
                       status=None if ok is None else (200 if ok else 401), granted=ok)
        for area, ok in granted.items()
    ))  # fmt: skip


NEEDED: dict[str, tuple[str, ...]] = {
    "ado.graph.list_users": ("identity.user",),
    "ado.graph.list_groups": ("identity.group",),
    "ado.wiki.list_wikis": ("code.repo",),
    "ado.git.list_repos": ("code.repo",),
}


def scope_stop(probes: ProviderProbes, needed: dict[str, tuple[str, ...]] = NEEDED) -> str | None:
    found = [c for c in resolve(probes, needed=needed).constraints
             if c.id == "source-token-scopes"]  # fmt: skip
    assert all(c.hard_stop for c in found)
    return found[0].message if found else None


def test_a_token_with_the_needed_scopes_has_no_scope_constraint() -> None:
    probes = replace(SEEDED, scopes=scopes(graph=True, wiki=True, code=True))
    assert scope_stop(probes) is None


def test_a_missing_scope_the_skills_need_is_a_hard_stop_naming_it() -> None:
    probes = replace(SEEDED, scopes=scopes(graph=False, wiki=False, code=True))
    message = scope_stop(probes)
    assert message is not None
    assert "Graph (Read), Wiki (Read)" in message
    assert "identity.group, identity.user" in message
    assert "Code (Read)" not in message


def test_a_missing_scope_no_skill_needs_is_not_a_stop() -> None:
    probes = replace(SEEDED, scopes=scopes(graph=True, code=True, build=False))
    assert scope_stop(probes) is None


def test_an_area_that_could_not_be_checked_is_not_a_stop() -> None:
    probes = replace(SEEDED, scopes=scopes(graph=None, code=True))
    assert scope_stop(probes) is None


def test_a_run_without_a_scope_check_has_no_scope_constraint() -> None:
    assert scope_stop(SEEDED) is None


def test_the_scope_stop_comes_after_the_provider_stops() -> None:
    probes = replace(SEEDED, scopes=scopes(graph=False))
    found = [c.id for c in resolve(probes, needed=NEEDED).constraints]
    assert found.index("source-token-scopes") > found.index("residency-mismatch")
    assert found[-1] == "identity-strategy"


# The map comes from the pack's skills, not from a list in code.
def test_the_needed_source_tools_come_from_the_packs_skills() -> None:
    needed = source_tools(load_skill_pack(SKILLS_DIR))
    assert all(tool.startswith("ado.") for tool in needed)
    assert "identity.user" in needed["ado.graph.list_users"]
    assert "code.repo" in needed["ado.git.list_repos"]
    assert not any(tool.startswith("github.") for tool in needed)
