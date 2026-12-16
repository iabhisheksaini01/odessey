from dataclasses import replace
from types import MappingProxyType
from typing import Any
from uuid import UUID

import pytest
from extraction_rig import PACK, REPO_SKILL
from pydantic import ValidationError
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.discovery import (
    ActivityTimeouts,
    DomainPlan,
    DomainTask,
    PlanSkip,
    RunInput,
)
from urmp_contracts.domains import DomainCatalog, OrgProposal
from urmp_contracts.human import RoleGrants
from urmp_contracts.skill_pack import SkillPack
from urmp_contracts.skills import Skill, SkillFrontMatter
from urmp_contracts.topology import ProjectRef, TopologyDecision
from urmp_control.discovery import PlanOrigin
from urmp_control.org_plan import (
    NO_SKILL,
    catalog_proposal,
    catalog_skill_problems,
    domain_coverage,
    org_evidence,
    org_plan,
)

pytestmark = pytest.mark.unit

# The org plan (doc 10, 7.2; ADR-045): the catalog's domains with the pack's coverage, the Org
# Supervisor's hierarchy and skips, what is left out, and the human's answers applied.
SOURCE = REPO_SKILL.front_matter.provider
RUN = RunInput(
    tenant="contoso-poc",
    run_id="run_0007",
    timeouts=ActivityTimeouts(attempt_seconds=600, total_seconds=3600),
    started_by="user:starter-1",
    roles=RoleGrants(),
    reminder_seconds=60,
)
CATALOG = DomainCatalog.model_validate(
    {
        "provider": SOURCE,
        "domains": {
            "identity": {"order": 1, "entities": {"user": ["graph/users"]}},
            "project": {"order": 2, "entities": {"project": ["core/projects"]}},
            "code": {
                "order": 3,
                "depends_on": ["project"],
                "entities": {
                    "repo": ["git/repositories"],
                    "repo-policy": ["policy/configurations"],
                    "pr": ["git/pull-requests"],
                },
            },
        },
    }
)


def variant(entity: str, domain: Domain) -> Skill:
    fm = REPO_SKILL.front_matter.model_copy(update={"entity": entity, "domain": domain})
    return replace(REPO_SKILL, front_matter=fm)


# A skill for settings no API exposes: it asks and reads nothing (ADR-049).
def asking_skill(entity: str, domain: Domain) -> Skill:
    fm = SkillFrontMatter.model_validate(
        {
            "entity": entity,
            "provider": SOURCE,
            "domain": domain,
            "version": "0.1.0",
            "checklist": [
                {"key": "q", "when": "always", "question": "Q?", "choices": ["a", "b"],
                 "blocking": False}
            ],
        }
    )  # fmt: skip
    return replace(REPO_SKILL, front_matter=fm, tools=None, extractor=None)


POLICY = variant("code.repo-policy", Domain.CODE)
PROJECT = variant("project.project", Domain.PROJECT)


def pack_of(*skills: Skill) -> SkillPack:
    return replace(PACK, skills=MappingProxyType({s.ref: s for s in skills}))


PACK3 = pack_of(REPO_SKILL, POLICY, PROJECT)


def evidence(pack: SkillPack = PACK3, decision: TopologyDecision | None = None) -> Any:
    return org_evidence(RUN, domain_coverage(CATALOG, pack, SOURCE), None, decision)


def proposal(**changes: Any) -> OrgProposal:
    base: dict[str, Any] = {
        "orders": [
            {"domain": "project", "order": 1, "reason": "projects first"},
            {"domain": "code", "order": 2, "reason": "after projects"},
        ],
        "summary": "Projects, then code.",
    }
    return OrgProposal.model_validate({**base, **changes})


def plan(pack: SkillPack = PACK3, **changes: Any) -> DomainPlan:
    return org_plan(pack, SOURCE, evidence(pack), proposal(**changes), PlanOrigin("agent"))


class TestCoverage:
    def test_each_domain_lists_the_entities_the_pack_covers(self) -> None:
        rows = {d.domain: (d.covered, d.missing) for d in domain_coverage(CATALOG, PACK3, SOURCE)}
        assert rows == {
            "identity": ((), ("user",)),
            "project": (("project",), ()),
            "code": (("repo", "repo-policy"), ("pr",)),
        }

    def test_domains_come_in_catalog_order(self) -> None:
        assert [d.domain for d in domain_coverage(CATALOG, PACK3, SOURCE)] == [
            "identity",
            "project",
            "code",
        ]

    def test_a_skill_of_questions_covers_its_entity(self) -> None:
        asking = asking_skill("code.pr", Domain.CODE)
        rows = {d.domain: d.covered for d in domain_coverage(CATALOG, pack_of(asking), SOURCE)}
        assert rows[Domain.CODE] == ("pr",)

    def test_a_skill_for_an_entity_the_catalog_lacks_is_a_problem(self) -> None:
        stray = variant("code.lfs", Domain.CODE)
        assert catalog_skill_problems(CATALOG, pack_of(stray), SOURCE) == [
            f"{stray.ref} is for code.lfs, which the {SOURCE} domain catalog does not list"
        ]


class TestPlan:
    def test_planned_domains_take_the_proposed_order_and_reason(self) -> None:
        tasks = plan().domains
        assert [(t.domain, t.order, t.reason) for t in tasks] == [
            ("project", 1, "projects first"),
            ("code", 2, "after projects"),
        ]
        assert tasks[1].skills == tuple(sorted((REPO_SKILL.ref, POLICY.ref)))
        assert tasks[1].depends_on == (Domain.PROJECT,)

    def test_the_catalog_order_is_kept_beside_the_proposed_one(self) -> None:
        assert plan().catalog_order == {"project": 2, "code": 3}

    def test_domains_and_entities_without_a_skill_are_skipped_with_the_reason(self) -> None:
        assert plan().skipped == (
            PlanSkip(kind="domain", target="identity", reason=NO_SKILL),
            PlanSkip(kind="entity", target="code.pr", reason=NO_SKILL),
        )

    def test_projects_the_topology_decision_excluded_are_listed(self) -> None:
        test1 = ProjectRef(id=UUID(int=1), name="test1")
        decided = TopologyDecision(tenant="contoso-poc", run_id="run_0007", topology="A",
                                   excluded=(test1,))  # fmt: skip
        built = org_plan(PACK3, SOURCE, evidence(decision=decided), proposal(), PlanOrigin("agent"))
        assert built.skipped[-1] == PlanSkip(
            kind="project", target="test1", reason="excluded by the topology decision"
        )

    def test_a_proposed_entity_skip_names_the_skill_it_drops(self) -> None:
        skip = {"target": "entity:code.repo-policy", "reason": "r", "evidence": ["ledger:1"]}
        (proposed,) = plan(skips=[skip]).proposed
        assert (proposed.kind, proposed.target, proposed.skill) == (
            "entity",
            "code.repo-policy",
            POLICY.ref,
        )

    def test_the_fallback_is_the_catalog_order_with_no_skips(self) -> None:
        fallback = catalog_proposal(evidence())
        assert [(o.domain, o.order) for o in fallback.orders] == [("project", 2), ("code", 3)]
        assert fallback.skips == ()


class TestDecide:
    def test_choosing_the_catalog_restores_its_order(self) -> None:
        decided = plan().decide(use_catalog=True, skips={})
        assert [(t.domain, t.order) for t in decided.domains] == [("project", 2), ("code", 3)]

    def test_a_kept_proposal_runs(self) -> None:
        skip = {"target": "domain:project", "reason": "r", "evidence": ["ledger:1"]}
        decided = plan(skips=[skip]).decide(use_catalog=False, skips={})
        assert [t.domain for t in decided.domains] == ["project", "code"]
        assert decided.proposed == ()

    def test_a_skipped_domain_is_left_out_with_its_decision(self) -> None:
        skip = {"target": "domain:project", "reason": "no projects", "evidence": ["ledger:1"]}
        decided = plan(skips=[skip]).decide(use_catalog=False, skips={"project": "dec:x"})
        assert [t.domain for t in decided.domains] == ["code"]
        assert decided.skipped[-1].model_dump(include={"target", "reason", "decision_id"}) == {
            "target": "project",
            "reason": "skipped by dec:x: no projects",
            "decision_id": "dec:x",
        }

    def test_a_skipped_entity_drops_only_its_skill(self) -> None:
        skip = {"target": "entity:code.repo-policy", "reason": "r", "evidence": ["ledger:1"]}
        decided = plan(skips=[skip]).decide(use_catalog=False, skips={"code.repo-policy": "dec:y"})
        assert decided.domains[1].skills == (REPO_SKILL.ref,)

    def test_a_domain_whose_every_skill_is_skipped_is_left_out(self) -> None:
        skip = {"target": "entity:project.project", "reason": "r", "evidence": ["ledger:1"]}
        decided = plan(skips=[skip]).decide(use_catalog=False, skips={"project.project": "dec:z"})
        assert [t.domain for t in decided.domains] == ["code"]


def test_a_plan_that_runs_a_domain_before_its_dependency_is_refused() -> None:
    project = DomainTask(domain=Domain.PROJECT, order=2, skills=(PROJECT.ref,))
    code = DomainTask(
        domain=Domain.CODE, order=2, skills=(REPO_SKILL.ref,), depends_on=(Domain.PROJECT,)
    )
    with pytest.raises(ValidationError, match="must run after project"):
        DomainPlan(source="agent", pack=PACK.ref, domains=(project, code))
