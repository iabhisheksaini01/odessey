import re
from collections.abc import Mapping
from dataclasses import dataclass

from urmp_contracts.discovery import RunInput
from urmp_contracts.providers import (
    AdoRegion,
    AdoRegions,
    Constraint,
    ProviderResolution,
    SourceProvider,
    TargetFlavor,
    TargetProvider,
)
from urmp_contracts.tools.ado import OrgRegion, TokenScopes
from urmp_contracts.tools.github import GitHubMeta, Organization

# Provider resolution (doc 10, 6.1; ADR-040): pure rules over what the probe tools returned. The
# product facts below are GitHub's and ADO's, not an org's.

# ADO Services reports deploymentType "hosted"; anything else is a Server install.
HOSTED = "hosted"
# GEI migrates ADO repositories only into GitHub Enterprise Cloud.
GHEC_PLAN = "enterprise"
# github.com keeps customer data in the United States; residency needs GHE.com, which the
# gateway does not reach yet (its GitHub dialect allows api.github.com only).
GITHUB_COM_GEOGRAPHY = "United States"
SCALE_UNIT = re.compile(r"^[a-z]+prod(?P<code>[a-z]+)[0-9]+$")


@dataclass(frozen=True, slots=True)
class ProviderProbes:
    region: OrgRegion
    meta: GitHubMeta
    org: Organization
    # The source token's scope areas; None for a run resolved before the check existed.
    scopes: TokenScopes | None = None


def _region(scale_unit: str | None, regions: AdoRegions) -> AdoRegion | None:
    found = SCALE_UNIT.match(scale_unit) if scale_unit else None
    return regions.scale_unit_codes.get(found["code"]) if found else None


def _source(endpoint: str, probe: OrgRegion, regions: AdoRegions) -> SourceProvider:
    region = _region(probe.scale_unit, regions)
    return SourceProvider(
        endpoint=endpoint,
        flavor="cloud" if probe.deployment_type == HOSTED else "server",
        deployment_type=probe.deployment_type,
        scale_unit=probe.scale_unit,
        region=region.region if region else None,
        geography=region.geography if region else None,
        tenant_id=probe.tenant_id,
    )


def _flavor(probes: ProviderProbes) -> TargetFlavor:
    if probes.meta.installed_version is not None:
        return "ghes"
    return "ghec" if probes.org.plan == GHEC_PLAN else "github"


def _target(endpoint: str, probes: ProviderProbes, emu: bool) -> TargetProvider:
    flavor = _flavor(probes)
    return TargetProvider(
        endpoint=endpoint,
        flavor=flavor,
        org_id=probes.org.id,
        plan=probes.org.plan,
        emu=emu,
        geography=GITHUB_COM_GEOGRAPHY,
    )


def _constraints(source: SourceProvider, target: TargetProvider) -> list[Constraint]:
    found: list[Constraint] = []
    if source.flavor == "server":
        found.append(
            Constraint(
                id="source-not-cloud",
                hard_stop=True,
                message=(
                    f"the source is Azure DevOps Server ({source.deployment_type}); GEI migrates"
                    " only from Azure DevOps Services, so it needs a Server to Services move first"
                ),
            )
        )
    if target.flavor != "ghec":
        found.append(
            Constraint(
                id="target-not-ghec",
                hard_stop=True,
                message=(
                    f"the target is {target.flavor} on plan {target.plan or 'unknown'}; GEI"
                    " migrates Azure DevOps repositories only into GitHub Enterprise Cloud"
                ),
            )
        )
    if source.geography is None:
        found.append(
            Constraint(
                id="region-unknown",
                hard_stop=True,
                message=(
                    f"scale unit {source.scale_unit or 'none'} has no region in the table, so"
                    " data residency cannot be checked"
                ),
            )
        )
    elif source.geography != target.geography:
        found.append(
            Constraint(
                id="residency-mismatch",
                hard_stop=True,
                message=(
                    f"source data is in {source.region} ({source.geography}); the target on"
                    f" github.com keeps data in {target.geography}, with no residency option"
                ),
            )
        )
    strategy = (
        "scim (EMU): accounts are provisioned from the identity provider"
        if target.emu
        else "invite_and_link (non-EMU): members are invited and linked to source identities"
    )
    found.append(
        Constraint(id="identity-strategy", hard_stop=False, message=f"identity_strategy={strategy}")
    )
    return found


# A scope the run's skills need and the token lacks: discovery would get 401 for each of their
# reads and leave the organization half read. Areas the check could not run are not stops.
def _scope_constraint(
    scopes: TokenScopes | None, needed: Mapping[str, tuple[str, ...]]
) -> Constraint | None:
    missing = [
        area for area in (scopes.areas if scopes else ())
        if area.granted is False and any(tool in needed for tool in area.tools)
    ]  # fmt: skip
    if not missing:
        return None
    entities = sorted({e for area in missing for t in area.tools for e in needed.get(t, ())})
    return Constraint(
        id="source-token-scopes",
        hard_stop=True,
        message=(
            f"the source token lacks {', '.join(a.scope for a in missing)}, so"
            f" {', '.join(entities)} would not be read; add the scopes to the token and start a"
            " new run, or accept and those reads fail"
        ),
    )


def resolve_providers(
    run: RunInput,
    probes: ProviderProbes,
    *,
    source: str,
    target: str,
    regions: AdoRegions,
    target_emu: bool,
    needed_tools: Mapping[str, tuple[str, ...]],
) -> ProviderResolution:
    resolved_source = _source(source, probes.region, regions)
    resolved_target = _target(target, probes, target_emu)
    constraints = _constraints(resolved_source, resolved_target)
    scope = _scope_constraint(probes.scopes, needed_tools)
    if scope is not None:
        constraints.insert(len(constraints) - 1, scope)
    return ProviderResolution(
        tenant=run.tenant,
        run_id=run.run_id,
        source=resolved_source,
        target=resolved_target,
        constraints=tuple(constraints),
    )
