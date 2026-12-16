from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError
from urmp_contracts.bulk import SnapshotDecision, SnapshotGrant
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.checklist import ChecklistQuestion, PlannedQuestion
from urmp_contracts.discovery import (
    ActivityTimeouts,
    DiscoveryResult,
    DomainPlan,
    DomainResult,
    DomainTask,
    EntityExtractionPlan,
    EntityFailure,
    EntityInvocation,
    EntitySetRef,
    Exclusion,
    RunInput,
    SkippedSkill,
    SnapshotRequest,
    entity_set_digest,
    invocation_id,
    record_hash,
)
from urmp_contracts.human import HumanAnswer
from urmp_contracts.ids import make_operation_id

pytestmark = pytest.mark.unit

SKILL = "azure-devops/code.repo@0.2.0"
OTHER = "azure-devops/code.ref@0.1.0"
TIMEOUTS = ActivityTimeouts(attempt_seconds=600, total_seconds=3600)
DIGEST = "sha256:" + "a" * 64


def run_input(**overrides: Any) -> RunInput:
    base: dict[str, Any] = {
        "tenant": "contoso-poc",
        "run_id": "run_0007",
        "scopes": [{"project": "alpha"}, {"project": "beta"}],
        "timeouts": TIMEOUTS,
        "started_by": "user:starter-1",
        "roles": {"approver": ["user:approver-1"]},
        "reminder_seconds": 14400,
    }
    return RunInput.model_validate({**base, **overrides})


def task(domain: Domain, order: int, *skills: str) -> DomainTask:
    return DomainTask(domain=domain, order=order, skills=skills or (SKILL,))


def invocation(skill: str = SKILL, project: str = "alpha", **overrides: Any) -> EntityInvocation:
    scope = {"project": project}
    base: dict[str, Any] = {
        "tenant": "contoso-poc",
        "run_id": "run_0007",
        "pack": "urmp-skills@0.4.0",
        "skill": skill,
        "mode": "deterministic",
        "scope": scope,
        "invocation_id": invocation_id(skill, scope),
    }
    return EntityInvocation.model_validate({**base, **overrides})


def set_ref(**overrides: Any) -> EntitySetRef:
    base: dict[str, Any] = {
        "tenant": "contoso-poc",
        "run_id": "run_0007",
        "invocation_id": invocation_id(SKILL, {"project": "alpha"}),
        "skill": SKILL,
        "entity": "repository",
        "count": 2,
        "digest": DIGEST,
        "source": "extractor",
    }
    return EntitySetRef.model_validate({**base, **overrides})


class TestRunInput:
    def test_accepts_no_constraint_by_default(self) -> None:
        assert run_input().accepted_constraints == ()

    def test_an_accepted_constraint_is_listed_once(self) -> None:
        with pytest.raises(ValidationError, match="more than once"):
            run_input(accepted_constraints=["residency-mismatch", "residency-mismatch"])

    # The topology decision gives the run its scopes (doc 10, 6.2; ADR-041).
    def test_a_run_starts_without_scopes(self) -> None:
        assert run_input(scopes=[]).scopes == ()

    def test_a_scope_cannot_be_listed_twice(self) -> None:
        with pytest.raises(ValidationError, match="more than once"):
            run_input(scopes=[{"project": "alpha"}, {"project": "alpha"}])

    def test_scope_keys_are_local_names(self) -> None:
        with pytest.raises(ValidationError, match="scopes"):
            run_input(scopes=[{"Project": "alpha"}])

    # Who started the run and who holds which role are fixed when it starts, so the workflow
    # checks updates against them without reading configuration (doc 10, 5.3; ADR-037).
    def test_names_who_started_it_and_the_roles(self) -> None:
        run = run_input()
        assert (run.started_by, run.roles.approver) == ("user:starter-1", ("user:approver-1",))

    def test_starter_is_a_principal(self) -> None:
        with pytest.raises(ValidationError, match="started_by"):
            run_input(started_by="someone")

    def test_reminder_interval_is_positive(self) -> None:
        with pytest.raises(ValidationError, match="reminder_seconds"):
            run_input(reminder_seconds=0)

    def test_total_timeout_holds_one_attempt(self) -> None:
        with pytest.raises(ValidationError, match="total_seconds"):
            ActivityTimeouts(attempt_seconds=60, total_seconds=59)


class TestInvocationId:
    def test_is_stable_for_the_same_skill_and_scope(self) -> None:
        first = invocation_id(SKILL, {"project": "alpha", "team": "t"})
        assert first == invocation_id(SKILL, {"team": "t", "project": "alpha"})
        assert first.startswith("inv_")

    def test_differs_by_skill_and_by_scope(self) -> None:
        ids = {
            invocation_id(SKILL, {"project": "alpha"}),
            invocation_id(OTHER, {"project": "alpha"}),
            invocation_id(SKILL, {"project": "beta"}),
        }
        assert len(ids) == 3

    def test_invocation_must_carry_its_own_id(self) -> None:
        with pytest.raises(ValidationError, match="invocation_id"):
            invocation(invocation_id=invocation_id(SKILL, {"project": "beta"}))


class TestDomainPlan:
    def test_orders_group_domains_by_order(self) -> None:
        plan = DomainPlan(
            source="fallback",
            reason="org_supervisor is not built",
            pack="urmp-skills@0.4.0",
            domains=(
                task(Domain.CODE, 3),
                task(Domain.IDENTITY, 1),
                task(Domain.PROJECT, 2),
                task(Domain.KNOWLEDGE, 3),
            ),
        )
        assert [[t.domain for t in order] for order in plan.orders()] == [
            [Domain.IDENTITY],
            [Domain.PROJECT],
            [Domain.CODE, Domain.KNOWLEDGE],
        ]

    def test_orders_run_in_number_order_whatever_the_numbers(self) -> None:
        plan = DomainPlan(
            source="agent",
            pack="urmp-skills@0.4.0",
            domains=(task(Domain.CODE, 33), task(Domain.IDENTITY, 2), task(Domain.PROJECT, 10)),
        )
        assert [order[0].order for order in plan.orders()] == [2, 10, 33]

    def test_a_domain_appears_once(self) -> None:
        with pytest.raises(ValidationError, match="more than once"):
            DomainPlan(
                source="agent",
                pack="urmp-skills@0.4.0",
                domains=(task(Domain.CODE, 1), task(Domain.CODE, 2)),
            )

    @pytest.mark.parametrize(("source", "reason"), [("fallback", None), ("agent", "why")])
    def test_reason_is_given_exactly_for_a_fallback(self, source: str, reason: str | None) -> None:
        with pytest.raises(ValidationError, match="reason"):
            DomainPlan.model_validate(
                {"source": source, "reason": reason, "pack": "p@1", "domains": []}
            )


class TestEntityExtractionPlan:
    def test_invocations_are_unique(self) -> None:
        with pytest.raises(ValidationError, match="more than once"):
            EntityExtractionPlan(
                domain=Domain.CODE,
                source="fallback",
                reason="domain_supervisor is not built",
                invocations=(invocation(), invocation()),
            )

    def test_invocations_belong_to_one_run(self) -> None:
        with pytest.raises(ValidationError, match="one run"):
            EntityExtractionPlan(
                domain=Domain.CODE,
                source="fallback",
                reason="r",
                invocations=(invocation(), invocation(project="beta", run_id="run_0008")),
            )


class TestEntitySetRef:
    def test_extractor_set_has_no_prompt_or_model(self) -> None:
        with pytest.raises(ValidationError, match="prompt_version"):
            set_ref(prompt_version="entity_agent@1", model_alias="fast")

    def test_agent_set_names_prompt_and_model(self) -> None:
        with pytest.raises(ValidationError, match="prompt_version"):
            set_ref(source="agent")
        ref = set_ref(source="agent", prompt_version="entity_agent@1", model_alias="fast")
        assert ref.fallback_reason is None

    def test_fallback_set_says_why(self) -> None:
        agent = {"prompt_version": "entity_agent@1", "model_alias": "fast"}
        with pytest.raises(ValidationError, match="fallback_reason"):
            set_ref(source="fallback", **agent)
        with pytest.raises(ValidationError, match="fallback_reason"):
            set_ref(source="agent", fallback_reason="x", **agent)

    def test_count_cannot_be_negative(self) -> None:
        with pytest.raises(ValidationError, match="count"):
            set_ref(count=-1)


class TestDigests:
    def test_record_hash_ignores_key_order(self) -> None:
        assert record_hash({"a": 1, "b": [1, 2]}) == record_hash({"b": [1, 2], "a": 1})
        assert record_hash({"a": 1}) != record_hash({"a": 2})

    def test_set_digest_ignores_record_order(self) -> None:
        hashes = [record_hash({"id": n}) for n in range(3)]
        assert entity_set_digest(hashes) == entity_set_digest(reversed(hashes))
        assert entity_set_digest(hashes) != entity_set_digest(hashes[:2])


class TestDomainResult:
    def test_collects_counts_by_source_with_failures_and_skips(self) -> None:
        plan = EntityExtractionPlan(
            domain=Domain.CODE,
            source="fallback",
            reason="domain_supervisor is not built",
            invocations=(invocation(), invocation(project="beta"), invocation(project="gamma")),
            skipped=(SkippedSkill(skill=OTHER, reason="bulk extraction is not built"),),
        )
        agent = {"prompt_version": "entity_agent@1", "model_alias": "fast"}
        refs = [
            set_ref(count=2),
            set_ref(count=3, source="fallback", fallback_reason="LLM_BLOCKED: no", **agent),
        ]
        failure = EntityFailure.of(plan.invocations[2], "EXTRACTION_FAILED", "refused")
        result = DomainResult.collect(plan, refs, [failure])
        assert (result.sets, result.records) == (2, 5)
        assert result.by_source == {"extractor": 1, "fallback": 1}
        assert result.failures == (failure,)
        assert result.skipped == plan.skipped
        assert (result.plan_source, result.plan_reason) == ("fallback", plan.reason)

    # Doc 10, 8.1 (ADR-051).
    def test_counts_the_items_its_sets_queued(self) -> None:
        plan = EntityExtractionPlan(domain=Domain.CODE, source="agent", invocations=(invocation(),))
        refs = [set_ref(count=1, unmapped=2), set_ref(count=1, unmapped=1, mapping_failed=1)]
        result = DomainResult.collect(plan, refs, [])
        assert (result.unmapped, result.mapping_failed) == (3, 1)

    def test_failure_carries_the_escalation_of_its_code(self) -> None:
        assert EntityFailure.of(invocation(), "SCOPE_DENIED", "no").escalation == "critical"
        assert EntityFailure.of(invocation(), "EXTRACTION_FAILED", "x").escalation == "recoverable"

    def test_failure_escalation_must_match_its_code(self) -> None:
        with pytest.raises(ValidationError, match="escalation"):
            EntityFailure.model_validate(
                {
                    "invocation_id": invocation().invocation_id,
                    "skill": SKILL,
                    "code": "SCOPE_DENIED",
                    "message": "no",
                    "escalation": "recoverable",
                }
            )

    def test_failure_message_is_cut_to_a_bounded_length(self) -> None:
        failure = EntityFailure.of(invocation(), "EXTRACTION_FAILED", "x" * 5000)
        assert len(failure.message) <= 1000


ASKED = ChecklistQuestion(
    key="public-projects",
    when="always",
    question="Does the organization allow public projects?",
    choices=("on", "off"),
    blocking=False,
)
ON_UNREADABLE = ChecklistQuestion(
    key="inventory",
    when="unreadable",
    question="Export the inventory by hand.",
    choices=("exported", "not_applicable"),
    blocking=True,
)
POLICIES = "azure-devops/governance.org-policies@0.1.0"


def asking_plan(*questions: PlannedQuestion) -> EntityExtractionPlan:
    return EntityExtractionPlan(
        domain=Domain.CODE,
        source="agent",
        invocations=(invocation(), invocation(OTHER)),
        questions=questions,
    )


# Doc 10, 7.4 (ADR-049): what a human answers instead of a read.
class TestChecklistItems:
    def test_an_always_question_becomes_an_item(self) -> None:
        result = DomainResult.collect(
            asking_plan(PlannedQuestion(skill=POLICIES, question=ASKED)), [], []
        )
        assert [item.id for item in result.checklist] == [
            "check:governance.org-policies:public-projects"
        ]

    def test_an_unreadable_read_asks_its_skills_question(self) -> None:
        plan = asking_plan(PlannedQuestion(skill=SKILL, question=ON_UNREADABLE))
        failure = EntityFailure.of(plan.invocations[0], "UNREADABLE", "refused (403)")
        (item,) = DomainResult.collect(plan, [], [failure]).checklist
        assert item.id == f"check:{failure.invocation_id}:inventory"
        assert (item.reason, item.blocking) == ("refused (403)", True)

    def test_an_unreadable_read_of_a_skill_without_a_question_gets_a_generic_item(self) -> None:
        plan = asking_plan(PlannedQuestion(skill=SKILL, question=ON_UNREADABLE))
        failure = EntityFailure.of(plan.invocations[1], "UNREADABLE", "not json")
        (item,) = DomainResult.collect(plan, [], [failure]).checklist
        assert item.id == f"check:{failure.invocation_id}:unreadable"

    def test_other_failures_raise_no_item(self) -> None:
        plan = asking_plan(PlannedQuestion(skill=SKILL, question=ON_UNREADABLE))
        failure = EntityFailure.of(plan.invocations[0], "PROVIDER_REJECTED", "400")
        assert DomainResult.collect(plan, [], [failure]).checklist == ()

    def test_a_plan_asks_each_skill_question_once(self) -> None:
        planned = PlannedQuestion(skill=POLICIES, question=ASKED)
        with pytest.raises(ValidationError, match="more than once"):
            asking_plan(planned, planned)


def test_discovery_result_totals_records_across_domains() -> None:
    plan = EntityExtractionPlan(domain=Domain.CODE, source="agent", invocations=(invocation(),))
    code = DomainResult.collect(plan, [set_ref(count=4)], [])
    result = DiscoveryResult(
        tenant="contoso-poc",
        run_id="run_0007",
        pack="urmp-skills@0.4.0",
        plan_source="fallback",
        plan_reason="org_supervisor is not built",
        domains=(code,),
        status="completed",
    )
    assert (result.records, result.failures) == (4, 0)


class TestExclusions:
    def test_excluded_invocation_is_skipped_with_its_decision(self) -> None:
        alpha, beta = invocation(project="alpha"), invocation(project="beta")
        plan = EntityExtractionPlan(domain=Domain.CODE, source="agent", invocations=(alpha, beta))
        decided = "dec:discover:" + beta.invocation_id + ":1"
        kept = plan.without((Exclusion(invocation_id=beta.invocation_id, decision_id=decided),))
        assert kept.invocations == (alpha,)
        assert kept.skipped == (
            SkippedSkill(skill=SKILL, reason=f"{beta.invocation_id} excluded by {decided}"),
        )

    def test_exclusion_of_an_invocation_not_planned_changes_nothing(self) -> None:
        plan = EntityExtractionPlan(domain=Domain.CODE, source="agent", invocations=(invocation(),))
        other = invocation_id(SKILL, {"project": "gamma"})
        kept = plan.without((Exclusion(invocation_id=other, decision_id="dec:x:1"),))
        assert kept == plan


# Bulk invocations and the run's snapshot decision (doc 10, 7.1; ADR-044).
def grant(invocation_: EntityInvocation) -> SnapshotGrant:
    op = make_operation_id(
        run_id="run_0007", target_entity=f"{invocation_.invocation_id}:repos", action="snapshot"
    )
    return SnapshotGrant(manifest_hash=DIGEST, operations={"repos": op})


class TestSnapshots:
    def plan(self) -> EntityExtractionPlan:
        bulk = invocation(project="alpha", mode="bulk")
        inline = invocation(project="beta")
        return EntityExtractionPlan(domain=Domain.CODE, source="agent", invocations=(bulk, inline))

    def test_an_approved_bulk_invocation_takes_its_grant(self) -> None:
        plan = self.plan()
        bulk, _ = plan.invocations
        decision = SnapshotDecision(
            decision_id="dec:snapshot", approved=True, grants={bulk.invocation_id: grant(bulk)}
        )
        kept = plan.with_snapshot(decision)
        assert [i.snapshot for i in kept.invocations] == [grant(bulk), None]
        assert kept.skipped == ()

    def test_a_skipped_snapshot_skips_the_bulk_invocations_only(self) -> None:
        plan = self.plan()
        bulk, inline = plan.invocations
        kept = plan.with_snapshot(SnapshotDecision(decision_id="dec:snapshot", approved=False))
        assert kept.invocations == (inline,)
        reason = f"{bulk.invocation_id} bulk skipped by dec:snapshot"
        assert kept.skipped == (SkippedSkill(skill=SKILL, reason=reason),)

    def test_without_a_decision_a_bulk_invocation_is_skipped(self) -> None:
        plan = self.plan()
        bulk, inline = plan.invocations
        kept = plan.with_snapshot(None)
        assert kept.invocations == (inline,)
        assert kept.skipped[0].reason == f"{bulk.invocation_id} bulk has no snapshot decision"

    def test_a_plan_without_bulk_invocations_is_unchanged(self) -> None:
        plan = EntityExtractionPlan(domain=Domain.CODE, source="agent", invocations=(invocation(),))
        assert plan.with_snapshot(None) == plan
        assert plan.bulk() == ()

    def test_only_a_bulk_invocation_carries_a_grant(self) -> None:
        with pytest.raises(ValidationError, match="only a bulk invocation"):
            invocation(snapshot=grant(invocation()))

    def test_a_request_lists_bulk_invocations_only(self) -> None:
        with pytest.raises(ValidationError, match="bulk invocations only"):
            SnapshotRequest(
                tenant="contoso-poc",
                run_id="run_0007",
                pack="urmp-skills@0.4.0",
                invocations=(invocation(),),
            )

    def test_a_request_holds_one_run_and_pack(self) -> None:
        other = invocation(mode="bulk", pack="urmp-skills@0.5.0")
        with pytest.raises(ValidationError, match="request's run and pack"):
            SnapshotRequest(
                tenant="contoso-poc",
                run_id="run_0007",
                pack="urmp-skills@0.4.0",
                invocations=(other,),
            )


def result(**overrides: Any) -> DiscoveryResult:
    plan = EntityExtractionPlan(domain=Domain.CODE, source="agent", invocations=(invocation(),))
    base: dict[str, Any] = {
        "tenant": "contoso-poc",
        "run_id": "run_0007",
        "pack": "urmp-skills@0.4.0",
        "plan_source": "fallback",
        "plan_reason": "org_supervisor is not built",
        "domains": (DomainResult.collect(plan, [set_ref(count=4)], []),),
        "status": "completed",
    }
    return DiscoveryResult.model_validate({**base, **overrides})


def test_aborted_result_carries_the_reason() -> None:
    assert result(status="aborted", abort_reason="wrong org").abort_reason == "wrong org"
    with pytest.raises(ValidationError, match="abort_reason"):
        result(status="aborted")
    with pytest.raises(ValidationError, match="abort_reason"):
        result(abort_reason="x")


def test_result_lists_the_answers_given() -> None:
    answer = HumanAnswer(
        kind="decision",
        key="dec:x:1",
        choice="exclude",
        by="user:approver-1",
        at=datetime(2026, 12, 6, tzinfo=UTC),
    )
    assert result(answers=(answer,)).answers == (answer,)


def test_a_run_stopped_before_its_plan_has_no_pack_and_no_domains() -> None:
    stopped = result(
        pack=None,
        plan_source=None,
        plan_reason=None,
        domains=(),
        status="aborted",
        abort_reason="residency-mismatch stopped by user:approver-1",
    )
    assert (stopped.pack, stopped.providers) == (None, None)


def test_a_result_without_a_plan_has_no_domains() -> None:
    with pytest.raises(ValidationError, match="plan"):
        result(pack=None, plan_source=None, plan_reason=None)


def test_a_plan_has_both_its_pack_and_its_source() -> None:
    with pytest.raises(ValidationError, match="plan"):
        result(plan_source=None, plan_reason=None)
