from urmp_contracts.canonical.entity import Domain
from urmp_contracts.discovery import DomainPlan, DomainTask, PlanSkip, RunInput
from urmp_contracts.domains import (
    DomainCatalog,
    DomainCoverage,
    DomainOrder,
    OrgEvidence,
    OrgProposal,
)
from urmp_contracts.skill_pack import SkillPack
from urmp_contracts.skills import Skill
from urmp_contracts.topology import TopologyDecision, TopologyEvidence

from urmp_control.discovery import PlanOrigin

# The org plan (doc 10, 7.2; ADR-045): the catalog's domains, the pack's coverage of their
# entities, the Org Supervisor's hierarchy and skips, and what is left out and why. Pure: the
# activity reads the run's facts and asks the agent.
NO_SKILL = "no skill in the pack yet"
CATALOG_ORDER = "the catalog's order"


def source_skills(pack: SkillPack, provider: str) -> dict[str, Skill]:
    return {
        skill.front_matter.entity: skill
        for skill in pack.skills.values()
        if skill.front_matter.provider == provider
        and (skill.front_matter.extract_mode is not None or skill.front_matter.asks_only())
    }


# A source skill for an entity the catalog does not list would never be planned.
def catalog_skill_problems(catalog: DomainCatalog, pack: SkillPack, provider: str) -> list[str]:
    known = catalog.entity_names()
    return sorted(
        f"{skill.ref} is for {entity}, which the {provider} domain catalog does not list"
        for entity, skill in source_skills(pack, provider).items()
        if entity not in known
    )


def domain_coverage(
    catalog: DomainCatalog, pack: SkillPack, provider: str
) -> tuple[DomainCoverage, ...]:
    skills = source_skills(pack, provider)
    rows = []
    for domain, entry in sorted(catalog.domains.items(), key=lambda d: (d[1].order, d[0])):
        names = list(entry.entities)
        rows.append(
            DomainCoverage(
                domain=domain,
                order=entry.order,
                depends_on=entry.depends_on,
                covered=tuple(e for e in names if f"{domain}.{e}" in skills),
                missing=tuple(e for e in names if f"{domain}.{e}" not in skills),
            )
        )
    return tuple(rows)


# The run's project facts come from the topology reads; a run started before them has none.
def org_evidence(
    run: RunInput,
    coverage: tuple[DomainCoverage, ...],
    topology: TopologyEvidence | None,
    decision: TopologyDecision | None,
) -> OrgEvidence:
    return OrgEvidence(
        tenant=run.tenant,
        run_id=run.run_id,
        domains=coverage,
        projects=topology.projects if topology else (),
        excluded_projects=tuple(p.name for p in decision.excluded) if decision else (),
        evidence=topology.evidence if topology else (),
    )


def catalog_proposal(evidence: OrgEvidence) -> OrgProposal:
    orders = tuple(
        DomainOrder(domain=d.domain, order=d.order, reason=CATALOG_ORDER)
        for d in evidence.planned()
    )
    return OrgProposal(orders=orders, summary=f"{len(orders)} domains in {CATALOG_ORDER}")


def _skipped(evidence: OrgEvidence) -> list[PlanSkip]:
    skipped = []
    for d in evidence.domains:
        if not d.planned:
            skipped.append(PlanSkip(kind="domain", target=d.domain, reason=NO_SKILL))
            continue
        skipped += [
            PlanSkip(kind="entity", target=f"{d.domain}.{e}", reason=NO_SKILL) for e in d.missing
        ]
    skipped += [
        PlanSkip(kind="project", target=name, reason="excluded by the topology decision")
        for name in evidence.excluded_projects
    ]
    return skipped


# A proposal without an order for a domain, which the agent's checks refuse, falls back to the
# catalog's order for it.
def org_plan(
    pack: SkillPack,
    provider: str,
    evidence: OrgEvidence,
    proposal: OrgProposal,
    origin: PlanOrigin,
) -> DomainPlan:
    skills = source_skills(pack, provider)
    tasks = [
        DomainTask(
            domain=d.domain,
            order=proposal.order_of(d.domain) or d.order,
            skills=tuple(sorted(skills[f"{d.domain}.{e}"].ref for e in d.covered)),
            entities=d.covered,
            depends_on=d.depends_on,
            reason=_order_reason(proposal, d.domain),
        )
        for d in evidence.planned()
    ]
    proposed = [
        PlanSkip(
            kind=s.kind,
            target=s.name,
            reason=s.reason,
            skill=skills[s.name].ref if s.kind == "entity" else None,
            evidence=s.evidence,
        )
        for s in proposal.skips
    ]
    return DomainPlan(
        source=origin.source,
        reason=origin.reason,
        pack=pack.ref,
        domains=tuple(tasks),
        catalog_order=_catalog_order(evidence),
        proposed=tuple(proposed),
        skipped=tuple(_skipped(evidence)),
        summary=proposal.summary,
    )


def _order_reason(proposal: OrgProposal, domain: str) -> str:
    found = next((o for o in proposal.orders if o.domain == domain), None)
    return found.reason if found is not None else CATALOG_ORDER


def _catalog_order(evidence: OrgEvidence) -> dict[Domain, int]:
    return {d.domain: d.order for d in evidence.planned()}
