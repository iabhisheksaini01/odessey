from datetime import UTC, datetime

import pytest
from urmp_contracts.errors import ChoiceInvalidError, FourEyesError, NotPendingError
from urmp_contracts.human import ApprovePlan, RoleGrants
from urmp_control.temporal.human import APPROVE, SEND_BACK, HumanGate

pytestmark = pytest.mark.unit

# Doc 10, 10.4 (ADR-060): a plan needs the profile's number of approvals from distinct
# approvers, none of them the run's starter; one send-back, with a reason, ends the request.
STARTER, FIRST, SECOND = "user:starter-1", "user:approver-1", "user:approver-2"
ROLES = RoleGrants(operator=(STARTER,), approver=(STARTER, FIRST, SECOND))
AT = datetime(2026, 12, 9, 11, 0, tzinfo=UTC)
PLAN = "sha256:" + "7" * 64


def gate(needed: int = 2) -> HumanGate:
    g = HumanGate(STARTER, ROLES)
    g.open_plan(PLAN, needed)
    return g


def test_one_approval_of_two_keeps_the_plan_waiting() -> None:
    g = gate()
    g.answer("plan", PLAN, APPROVE, FIRST, AT)
    assert g.answered("plan", PLAN) is None
    assert [a.by for a in g.approvals(PLAN)] == [FIRST]
    assert g.pending_plan() == (PLAN, 2, (FIRST,), ())


def test_the_second_distinct_approval_approves_the_plan() -> None:
    g = gate()
    g.answer("plan", PLAN, APPROVE, FIRST, AT)
    g.answer("plan", PLAN, APPROVE, SECOND, AT)
    assert g.answered("plan", PLAN) is not None
    assert [a.by for a in g.approvals(PLAN)] == [FIRST, SECOND]
    assert g.pending_plan() is None


def test_the_same_approver_cannot_count_twice() -> None:
    g = gate()
    g.answer("plan", PLAN, APPROVE, FIRST, AT)
    with pytest.raises(ChoiceInvalidError, match="already approved"):
        g.check("plan", PLAN, APPROVE, FIRST)


def test_the_starter_cannot_approve_even_when_more_are_needed() -> None:
    with pytest.raises(FourEyesError):
        gate().check("plan", PLAN, APPROVE, STARTER)


def test_a_send_back_needs_a_reason() -> None:
    with pytest.raises(ChoiceInvalidError, match="needs a reason"):
        gate().check("plan", PLAN, SEND_BACK, FIRST)


def test_a_send_back_ends_the_request_at_once() -> None:
    g = gate()
    g.answer("plan", PLAN, APPROVE, FIRST, AT)
    sent = g.answer("plan", PLAN, SEND_BACK, SECOND, AT, reason="legacy-billing needs a decision")
    assert g.answered("plan", PLAN) == sent
    with pytest.raises(NotPendingError):
        g.check("plan", PLAN, APPROVE, FIRST)


def test_one_approval_is_enough_by_default() -> None:
    g = gate(needed=1)
    g.answer("plan", PLAN, APPROVE, FIRST, AT)
    assert g.answered("plan", PLAN) is not None


def test_a_send_back_update_without_a_reason_is_refused() -> None:
    with pytest.raises(ValueError, match="reason"):
        ApprovePlan(manifest_hash=PLAN, approver=FIRST, choice="send_back")
    assert ApprovePlan(manifest_hash=PLAN, approver=FIRST).choice == "approve"


# Doc 10, 10.5 (ADR-061): an approval must acknowledge each high finding of the review by id.
def test_approving_without_acknowledging_a_high_finding_is_refused() -> None:
    g = HumanGate(STARTER, ROLES)
    g.open_plan(PLAN, 1, acknowledge=("rule:widening",))
    with pytest.raises(ChoiceInvalidError, match="rule:widening"):
        g.check("plan", PLAN, APPROVE, FIRST)


def test_an_acknowledged_approval_keeps_what_it_acknowledged() -> None:
    g = HumanGate(STARTER, ROLES)
    g.open_plan(PLAN, 1, acknowledge=("rule:widening",))
    answer = g.answer("plan", PLAN, APPROVE, FIRST, AT, acknowledged=("rule:widening",))
    assert answer.acknowledged == ("rule:widening",)
    assert g.answered("plan", PLAN) == answer


def test_a_send_back_needs_no_acknowledgement() -> None:
    g = HumanGate(STARTER, ROLES)
    g.open_plan(PLAN, 1, acknowledge=("rule:widening",))
    g.answer("plan", PLAN, SEND_BACK, FIRST, AT, reason="widening needs the owner")
    assert g.answered("plan", PLAN) is not None
