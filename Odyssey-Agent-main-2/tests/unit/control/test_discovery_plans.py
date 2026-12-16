from dataclasses import replace
from types import MappingProxyType
from typing import Any

import pytest
from extraction_rig import PACK, REPO_SKILL
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.checklist import ChecklistQuestion
from urmp_contracts.discovery import (
    ActivityTimeouts,
    DomainTask,
    RunInput,
    SkippedSkill,
    invocation_id,
)
from urmp_contracts.errors import ConfigError
from urmp_contracts.human import RoleGrants
from urmp_contracts.modes import ModePick, ModeProposal
from urmp_contracts.skill_pack import SkillPack
from urmp_contracts.skills import ExtractMode, Skill, SkillFrontMatter
from urmp_control.agents.catalog import catalog_entry
from urmp_control.discovery import (
    PlanOrigin,
    default_extraction_plan,
    domain_candidates,
    extraction_plan,
    has_choice,
    mode_evidence,
)

pytestmark = pytest.mark.unit

# The discovery plans (ADR-035, ADR-044): every domain with source skills until the Org
# Supervisor (doc 10, 7.2) is built; per domain, each skill in every run scope that holds its
# inputs, in the mode the domain supervisor picks as the volume rule judges it (7.1).
SOURCE = REPO_SKILL.front_matter.provider
TIMEOUTS = ActivityTimeouts(attempt_seconds=600, total_seconds=3600)


def run(*scopes: dict[str, str]) -> RunInput:
    return RunInput(
        tenant="contoso-poc",
        run_id="run_0007",
        scopes=scopes or ({"project": "alpha"},),
        timeouts=TIMEOUTS,
        started_by="user:starter-1",
        roles=RoleGrants(),
        reminder_seconds=60,
    )


def variant(name: str, **front: Any) -> Skill:
    fm = REPO_SKILL.front_matter.model_copy(update={"entity": f"code.{name}", **front})
    return replace(REPO_SKILL, front_matter=fm)


def pack_of(*skills: Skill) -> SkillPack:
    return replace(PACK, skills=MappingProxyType({s.ref: s for s in skills}))


def code_task(*skills: Skill) -> DomainTask:
    return DomainTask(domain=Domain.CODE, order=1, skills=tuple(s.ref for s in skills))


QUESTION = {"key": "q", "when": "always", "question": "Q?", "choices": ["a", "b"],
            "blocking": False}  # fmt: skip


def asking(name: str) -> Skill:
    fm = SkillFrontMatter.model_validate(
        {"entity": f"code.{name}", "provider": SOURCE, "domain": "code", "version": "0.1.0",
         "checklist": [QUESTION]}
    )  # fmt: skip
    return replace(REPO_SKILL, front_matter=fm, tools=None, extractor=None)


# Doc 10, 7.4 (ADR-049).
class TestQuestions:
    def test_a_skill_of_questions_is_asked_not_run(self) -> None:
        policies = asking("policies")
        plan = default_extraction_plan(pack_of(policies), code_task(policies), run())
        assert (plan.invocations, plan.skipped) == ((), ())
        assert [(q.skill, q.question.key) for q in plan.questions] == [(policies.ref, "q")]

    def test_a_source_skill_carries_its_unreadable_question(self) -> None:
        own = {**QUESTION, "key": "inventory", "when": "unreadable"}
        fm = REPO_SKILL.front_matter.model_copy(
            update={"checklist": (ChecklistQuestion.model_validate(own),)}
        )
        repo = replace(REPO_SKILL, front_matter=fm)
        plan = default_extraction_plan(pack_of(repo), code_task(repo), run())
        assert len(plan.invocations) == 1
        assert [(q.skill, q.question.key) for q in plan.questions] == [(repo.ref, "inventory")]


class TestExtractionPlan:
    def test_deterministic_skill_runs_in_each_scope_with_its_inputs_only(self) -> None:
        scopes = ({"project": "alpha", "team": "x"}, {"project": "beta"})
        plan = default_extraction_plan(PACK, code_task(REPO_SKILL), run(*scopes))
        entry = catalog_entry("domain_supervisor")
        assert (plan.source, plan.reason) == (
            "fallback",
            f"domain_supervisor is {entry.status}: {entry.fallback}",
        )
        assert [(i.mode, i.scope, i.skill) for i in plan.invocations] == [
            ("deterministic", {"project": "alpha"}, REPO_SKILL.ref),
            ("deterministic", {"project": "beta"}, REPO_SKILL.ref),
        ]
        assert plan.invocations[0].invocation_id == invocation_id(
            REPO_SKILL.ref, {"project": "alpha"}
        )
        assert {(i.tenant, i.run_id, i.pack) for i in plan.invocations} == {
            ("contoso-poc", "run_0007", PACK.ref)
        }

    def test_scopes_that_narrow_to_the_same_inputs_run_once(self) -> None:
        scopes = ({"project": "alpha", "team": "x"}, {"project": "alpha", "team": "y"})
        plan = default_extraction_plan(PACK, code_task(REPO_SKILL), run(*scopes))
        assert [i.scope for i in plan.invocations] == [{"project": "alpha"}]

    # Users and other org-level entities (ADR-046).
    def test_a_skill_without_inputs_runs_once_per_run(self) -> None:
        assert REPO_SKILL.extractor is not None
        org = replace(REPO_SKILL, extractor=REPO_SKILL.extractor.model_copy(update={"inputs": ()}))
        scopes = ({"project": "alpha"}, {"project": "beta"})
        plan = default_extraction_plan(pack_of(org), code_task(org), run(*scopes))
        assert [i.scope for i in plan.invocations] == [{}]

    def test_scopes_without_an_input_are_left_out(self) -> None:
        scopes = ({"team": "x"}, {"project": "beta"})
        plan = default_extraction_plan(PACK, code_task(REPO_SKILL), run(*scopes))
        assert [i.scope for i in plan.invocations] == [{"project": "beta"}]

    def test_skill_no_scope_fits_is_skipped_with_its_inputs(self) -> None:
        plan = default_extraction_plan(PACK, code_task(REPO_SKILL), run({"team": "x"}))
        assert plan.invocations == ()
        assert plan.skipped == (
            SkippedSkill(skill=REPO_SKILL.ref, reason="no run scope holds project"),
        )

    def test_agentic_skill_runs_the_entity_agent_on_its_inputs(self) -> None:
        agentic = variant("agentic", extract_mode=ExtractMode.AGENTIC)
        plan = default_extraction_plan(
            pack_of(agentic), code_task(agentic), run({"project": "alpha", "team": "x"})
        )
        assert [(i.mode, i.scope) for i in plan.invocations] == [("agentic", {"project": "alpha"})]

    def test_agentic_skill_without_an_extractor_gets_the_whole_scope(self) -> None:
        agentic = replace(
            variant("loose", extract_mode=ExtractMode.AGENTIC, extractor=None), extractor=None
        )
        scope = {"project": "alpha", "team": "x"}
        plan = default_extraction_plan(pack_of(agentic), code_task(agentic), run(scope))
        assert [i.scope for i in plan.invocations] == [scope]

    def test_a_skill_that_can_run_in_no_mode_is_skipped(self) -> None:
        bulk = replace(
            variant("bulk", extract_mode=ExtractMode.BULK, volume=None, extractor=None),
            extractor=None,
            evals=None,
        )
        plan = default_extraction_plan(pack_of(bulk), code_task(bulk), run())
        assert (plan.invocations, plan.skipped) == (
            (),
            (
                SkippedSkill(
                    skill=bulk.ref,
                    reason="the skill declares bulk mode, but no extractor call names a bulk tool",
                ),
            ),
        )

    def test_a_skill_declaring_bulk_with_a_bulk_call_runs_in_bulk(self) -> None:
        bulk = variant("bulk", extract_mode=ExtractMode.BULK)
        plan = default_extraction_plan(pack_of(bulk), code_task(bulk), run())
        assert [(i.mode, i.mode_source) for i in plan.invocations] == [("bulk", "declared")]

    def test_skill_without_canonical_records_is_skipped(self) -> None:
        loose = variant("loose", canonical=None)
        plan = default_extraction_plan(pack_of(loose), code_task(loose), run())
        assert plan.skipped == (
            SkippedSkill(skill=loose.ref, reason="the skill declares no canonical records"),
        )

    def test_skills_keep_the_order_the_task_names(self) -> None:
        ref = variant("ref")
        plan = default_extraction_plan(pack_of(REPO_SKILL, ref), code_task(ref, REPO_SKILL), run())
        assert [i.skill for i in plan.invocations] == [ref.ref, REPO_SKILL.ref]

    def test_task_naming_a_skill_outside_the_pack_is_refused(self) -> None:
        task = DomainTask(domain=Domain.CODE, order=1, skills=("azure-devops/code.ghost@0.1.0",))
        with pytest.raises(ConfigError, match="ghost"):
            default_extraction_plan(PACK, task, run())

    def test_task_naming_a_skill_of_another_domain_is_refused(self) -> None:
        task = DomainTask(domain=Domain.KNOWLEDGE, order=1, skills=(REPO_SKILL.ref,))
        with pytest.raises(ConfigError, match="knowledge"):
            default_extraction_plan(PACK, task, run())

    def test_task_naming_a_target_skill_is_refused(self) -> None:
        target = variant("target", extract_mode=None, similarity={"key": "$.name"})
        with pytest.raises(ConfigError, match="not a source skill"):
            default_extraction_plan(pack_of(target), code_task(target), run())


ALPHA = invocation_id(REPO_SKILL.ref, {"project": "alpha"})
BETA = invocation_id(REPO_SKILL.ref, {"project": "beta"})


def planned(
    counts: dict[str, int | None], *picks: ModePick, origin: PlanOrigin | None = None
) -> Any:
    scopes = run({"project": "alpha"}, {"project": "beta"})
    found = domain_candidates(PACK, code_task(REPO_SKILL), scopes)
    proposal = ModeProposal(picks=picks) if picks else None
    return extraction_plan(
        PACK, scopes, Domain.CODE, found, counts, proposal, origin or PlanOrigin("agent")
    )


def pick(invocation: str, mode: Any, reason: str = "the agent's reason") -> ModePick:
    return ModePick(invocation_id=invocation, mode=mode, reason=reason)


class TestModes:
    def test_the_repo_skill_supports_every_mode(self) -> None:
        assert REPO_SKILL.modes() == set(ExtractMode)

    def test_a_count_past_inline_max_forces_bulk_whatever_the_pick(self) -> None:
        plan = planned({ALPHA: 500, BETA: 3}, pick(ALPHA, "agentic"), pick(BETA, "deterministic"))
        alpha, beta = plan.invocations
        assert (alpha.mode, alpha.mode_source, alpha.volume) == ("bulk", "rule", 500)
        assert alpha.mode_reason is not None
        assert "inline_max 80" in alpha.mode_reason
        assert (beta.mode, beta.mode_source, beta.mode_reason) == (
            "deterministic", "agent", "the agent's reason",
        )  # fmt: skip

    def test_an_agentic_pick_past_agentic_max_gives_way_to_the_declared_mode(self) -> None:
        (alpha, _) = planned({ALPHA: 50, BETA: 3}, pick(ALPHA, "agentic")).invocations
        assert (alpha.mode, alpha.mode_source) == ("deterministic", "rule")
        assert alpha.mode_reason is not None
        assert "agentic_max 25" in alpha.mode_reason

    def test_an_agentic_pick_within_the_limit_stands(self) -> None:
        (alpha, _) = planned({ALPHA: 4}, pick(ALPHA, "agentic", "four repositories")).invocations
        assert (alpha.mode, alpha.mode_source, alpha.mode_reason) == (
            "agentic", "agent", "four repositories",
        )  # fmt: skip

    def test_without_a_pick_the_declared_mode_runs_unless_the_rule_says_otherwise(self) -> None:
        alpha, beta = planned({ALPHA: 500, BETA: None}).invocations
        assert (alpha.mode, alpha.mode_source) == ("bulk", "rule")
        assert (beta.mode, beta.mode_source, beta.volume) == ("deterministic", "declared", None)

    def test_the_plan_says_where_it_came_from(self) -> None:
        assert planned({}).source == "agent"
        fallback = planned({}, origin=PlanOrigin("fallback", "the model did not answer"))
        assert (fallback.source, fallback.reason) == ("fallback", "the model did not answer")

    def test_the_supervisor_sees_counts_and_limits_but_no_scope(self) -> None:
        scopes = run({"project": "alpha"})
        found, _ = domain_candidates(PACK, code_task(REPO_SKILL), scopes)
        evidence = mode_evidence(scopes, Domain.CODE, found, {ALPHA: 12})
        (candidate,) = evidence.candidates
        assert candidate.model_dump(exclude_none=True) == {
            "invocation_id": ALPHA,
            "skill": REPO_SKILL.ref,
            "declared": "deterministic",
            "supported": ("bulk", "deterministic", "agentic"),
            "volume": 12,
            "agentic_max": 25,
            "inline_max": 80,
            "volume_hint": REPO_SKILL.front_matter.volume_hint,
        }
        assert "alpha" not in evidence.model_dump_json()

    @pytest.mark.parametrize(("count", "choice"), [(4, True), (50, True), (500, False)])
    def test_only_a_candidate_with_more_than_one_allowed_mode_is_a_choice(
        self, count: int, choice: bool
    ) -> None:
        found, _ = domain_candidates(PACK, code_task(REPO_SKILL), run())
        assert has_choice(found[0], count) is choice
