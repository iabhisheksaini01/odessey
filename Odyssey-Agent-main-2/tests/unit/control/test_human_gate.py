from datetime import UTC, datetime

import pytest
from urmp_contracts.errors import (
    ChoiceInvalidError,
    FourEyesError,
    NotPendingError,
    RoleMissingError,
)
from urmp_contracts.human import Abort, Decision, RoleGrants
from urmp_control.temporal.human import APPROVE, HumanGate

pytestmark = pytest.mark.unit

# The workflow-side state of doc 10, 5.3 (ADR-037): open requests, answers, pause and abort.
STARTER = "user:starter-1"
APPROVER = "user:approver-1"
OPERATOR = "user:ops-1"
RULES = "user:rules-1"
OUTSIDER = "user:someone-1"
ROLES = RoleGrants(
    operator=(STARTER, OPERATOR),
    approver=(STARTER, APPROVER),
    rule_approver=(RULES,),
)
AT = datetime(2026, 12, 6, 9, 30, tzinfo=UTC)
PLAN = "sha256:" + "7" * 64
OTHER_PLAN = "sha256:" + "8" * 64


def decision(n: int = 1) -> Decision:
    return Decision(
        id=f"dec:discover:inv_{n:024x}:1",
        run_id="run_0007",
        question="failed",
        options=("retry", "exclude"),
        default="retry",
    )


def gate() -> HumanGate:
    return HumanGate(STARTER, ROLES)


class TestDecisions:
    def test_asked_decision_is_pending_until_answered(self) -> None:
        g = gate()
        g.ask(decision())
        assert g.pending_decisions() == (decision(),)
        answer = g.answer("decision", decision().id, "exclude", APPROVER, AT)
        assert (answer.kind, answer.key, answer.choice, answer.by, answer.at) == (
            "decision",
            decision().id,
            "exclude",
            APPROVER,
            AT,
        )
        assert g.pending_decisions() == ()
        assert g.answered("decision", decision().id) == answer

    def test_pending_decisions_keep_the_order_asked(self) -> None:
        g = gate()
        for n in (3, 1, 2):
            g.ask(decision(n))
        assert [d.id for d in g.pending_decisions()] == [decision(n).id for n in (3, 1, 2)]

    def test_answers_keep_the_order_given(self) -> None:
        g = gate()
        g.ask(decision(1))
        g.ask(decision(2))
        g.answer("decision", decision(2).id, "retry", APPROVER, AT)
        g.answer("decision", decision(1).id, "exclude", APPROVER, AT)
        assert [a.key for a in g.answers()] == [decision(2).id, decision(1).id]

    def test_the_starter_may_answer_a_decision(self) -> None:
        g = gate()
        g.ask(decision())
        g.check("decision", decision().id, "retry", STARTER)

    def test_unknown_decision_is_not_pending(self) -> None:
        with pytest.raises(NotPendingError, match="decision dec:x:1"):
            gate().check("decision", "dec:x:1", "retry", APPROVER)

    def test_a_decision_is_answered_once(self) -> None:
        g = gate()
        g.ask(decision())
        g.answer("decision", decision().id, "retry", APPROVER, AT)
        with pytest.raises(NotPendingError):
            g.answer("decision", decision().id, "exclude", APPROVER, AT)

    def test_answer_needs_the_approver_role(self) -> None:
        g = gate()
        g.ask(decision())
        with pytest.raises(RoleMissingError, match="approver"):
            g.check("decision", decision().id, "retry", OPERATOR)

    def test_choice_must_be_an_option(self) -> None:
        g = gate()
        g.ask(decision())
        with pytest.raises(ChoiceInvalidError, match="retry, exclude"):
            g.check("decision", decision().id, "skip", APPROVER)

    def test_a_refused_answer_changes_nothing(self) -> None:
        g = gate()
        g.ask(decision())
        with pytest.raises(RoleMissingError):
            g.answer("decision", decision().id, "retry", OUTSIDER, AT)
        assert g.pending_decisions() == (decision(),)
        assert g.answers() == ()

    def test_asking_the_same_decision_twice_is_refused(self) -> None:
        g = gate()
        g.ask(decision())
        with pytest.raises(ValueError, match="already"):
            g.ask(decision())


# The plan is not built yet (doc 10, Phase 10); its request goes through the same path.
class TestPlanApproval:
    def test_approver_who_did_not_start_the_run_approves(self) -> None:
        g = gate()
        g.open("plan", PLAN)
        assert g.answer("plan", PLAN, APPROVE, APPROVER, AT).choice == APPROVE

    def test_the_starter_may_not_approve_the_plan(self) -> None:
        g = gate()
        g.open("plan", PLAN)
        with pytest.raises(FourEyesError, match="started the run"):
            g.check("plan", PLAN, APPROVE, STARTER)

    def test_approval_needs_the_approver_role(self) -> None:
        g = gate()
        g.open("plan", PLAN)
        with pytest.raises(RoleMissingError):
            g.check("plan", PLAN, APPROVE, OPERATOR)

    def test_approval_names_the_hash_awaiting_approval(self) -> None:
        g = gate()
        g.open("plan", PLAN)
        with pytest.raises(NotPendingError):
            g.check("plan", OTHER_PLAN, APPROVE, APPROVER)

    def test_no_plan_awaits_approval_until_one_is_opened(self) -> None:
        with pytest.raises(NotPendingError, match="plan"):
            gate().check("plan", PLAN, APPROVE, APPROVER)


class TestRulesAndChecklist:
    def test_rule_needs_the_rule_approver_role(self) -> None:
        g = gate()
        g.open("rule", "rule:team-rename@2")
        with pytest.raises(RoleMissingError, match="rule_approver"):
            g.check("rule", "rule:team-rename@2", APPROVE, APPROVER)
        g.check("rule", "rule:team-rename@2", APPROVE, RULES)

    def test_checklist_answer_is_one_of_the_item_options(self) -> None:
        g = gate()
        g.open("checklist", "check:ssh_auth", ("on", "off"))
        g.check("checklist", "check:ssh_auth", "on", OPERATOR)
        with pytest.raises(ChoiceInvalidError):
            g.check("checklist", "check:ssh_auth", "maybe", OPERATOR)


class TestSignals:
    def test_operator_pauses_and_resumes(self) -> None:
        g = gate()
        assert g.pause(OPERATOR)
        assert g.paused
        assert g.resume(OPERATOR)
        assert not g.paused

    def test_signal_from_a_principal_without_the_operator_role_is_ignored(self) -> None:
        g = gate()
        assert not g.pause(APPROVER)
        assert not g.paused
        assert not g.abort(Abort(reason="stop", by=OUTSIDER))
        assert g.aborted is None

    def test_first_abort_is_kept(self) -> None:
        g = gate()
        first = Abort(reason="wrong org", by=OPERATOR)
        assert g.abort(first)
        assert not g.abort(Abort(reason="again", by=STARTER))
        assert g.aborted == first


# Doc 10, 9.2 (ADR-056): an option that destroys what exists needs the human's reason.
def destructive() -> Decision:
    return Decision(
        id="dec:reconcile:" + "a" * 24,
        run_id="run_0007",
        question="exists",
        options=("rename_target", "delete_target"),
        default="rename_target",
        needs_reason=("delete_target",),
    )


class TestReasons:
    def test_an_option_that_needs_a_reason_is_refused_without_one(self) -> None:
        g = gate()
        g.ask(destructive())
        with pytest.raises(ChoiceInvalidError, match="needs a reason"):
            g.answer("decision", destructive().id, "delete_target", APPROVER, AT)

    def test_the_reason_is_kept_with_the_answer(self) -> None:
        g = gate()
        g.ask(destructive())
        found = g.answer("decision", destructive().id, "delete_target", APPROVER, AT, "a copy")
        assert (found.choice, found.reason) == ("delete_target", "a copy")

    def test_an_option_without_the_need_takes_no_reason(self) -> None:
        g = gate()
        g.ask(destructive())
        assert g.answer("decision", destructive().id, "rename_target", APPROVER, AT).reason is None

    def test_the_default_never_needs_a_reason(self) -> None:
        with pytest.raises(ValueError, match="default"):
            Decision.model_validate({**destructive().model_dump(), "default": "delete_target"})


# Doc 10, 11.4 (ADR-066): who approved a rule's scenario may not approve the rule.
def test_an_excluded_principal_may_not_answer_the_request() -> None:
    gate = HumanGate(STARTER, RoleGrants(rule_approver=(RULES, OUTSIDER)))
    gate.open("rule", "rule:x@1", (APPROVE, "reject"), excluded=(RULES,))
    with pytest.raises(FourEyesError, match="answered an earlier step"):
        gate.answer("rule", "rule:x@1", APPROVE, RULES, AT)
    assert gate.answer("rule", "rule:x@1", APPROVE, OUTSIDER, AT).by == OUTSIDER
