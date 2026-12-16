from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError
from urmp_contracts.human import (
    FOUR_EYES,
    REQUEST_ROLES,
    Abort,
    AnswerDecision,
    Decision,
    HumanAnswer,
    Progress,
    Reminder,
    RoleGrants,
)

pytestmark = pytest.mark.unit

# Doc 10, 5.3 and 15.3 (ADR-037).
APPROVER = "user:approver-1"
OPERATOR = "user:ops-1"
AT = datetime(2026, 12, 6, 9, 30, tzinfo=UTC)


def decision(**overrides: Any) -> Decision:
    base: dict[str, Any] = {
        "id": "dec:discover:inv_0123456789abcdef01234567:1",
        "run_id": "run_0007",
        "question": "azure-devops/code.repo@0.2.0 failed with SCOPE_DENIED",
        "options": ["retry", "exclude"],
        "default": "retry",
        "evidence": ["inv_0123456789abcdef01234567"],
    }
    return Decision.model_validate({**base, **overrides})


class TestRoles:
    def test_role_table_follows_the_control_surface(self) -> None:
        assert dict(REQUEST_ROLES) == {
            "plan": "approver",
            "decision": "approver",
            "rule": "rule_approver",
            "checklist": "operator",
        }

    def test_only_plan_approval_needs_four_eyes(self) -> None:
        assert frozenset({"plan"}) == FOUR_EYES

    def test_a_principal_holds_only_the_roles_granted(self) -> None:
        roles = RoleGrants(approver=(APPROVER,), operator=(OPERATOR,))
        assert roles.holds(APPROVER, "approver")
        assert not roles.holds(APPROVER, "operator")
        assert not roles.holds(OPERATOR, "rule_approver")

    def test_nobody_holds_a_role_by_default(self) -> None:
        assert not RoleGrants().holds(APPROVER, "approver")

    def test_a_principal_listed_twice_in_a_role_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="approver"):
            RoleGrants(approver=(APPROVER, APPROVER))

    @pytest.mark.parametrize("principal", ["approver", "User:x", "user:", "user:a b", ":x"])
    def test_principal_is_kind_colon_name(self, principal: str) -> None:
        with pytest.raises(ValidationError):
            RoleGrants(approver=(principal,))


class TestDecision:
    def test_decision_follows_the_doc_schema(self) -> None:
        made = decision()
        assert (made.options, made.default, made.affects_operations) == (
            ("retry", "exclude"),
            "retry",
            (),
        )

    def test_default_must_be_an_option(self) -> None:
        with pytest.raises(ValidationError, match="default"):
            decision(default="skip")

    def test_options_are_unique_and_at_least_two(self) -> None:
        with pytest.raises(ValidationError, match="options"):
            decision(options=["retry", "retry"])
        with pytest.raises(ValidationError):
            decision(options=["retry"], default=None)

    def test_id_starts_with_dec(self) -> None:
        with pytest.raises(ValidationError):
            decision(id="inv_0123")


class TestMessages:
    def test_answer_records_who_and_when(self) -> None:
        answer = HumanAnswer(kind="decision", key="dec:x:1", choice="retry", by=APPROVER, at=AT)
        assert answer.at.tzinfo is not None

    def test_answer_time_must_carry_a_zone(self) -> None:
        with pytest.raises(ValidationError):
            HumanAnswer(
                kind="decision", key="dec:x:1", choice="retry", by=APPROVER, at=datetime(2026, 1, 1)
            )

    def test_answer_names_a_decision_id(self) -> None:
        with pytest.raises(ValidationError):
            AnswerDecision(decision_id="x", choice="retry", by=APPROVER)

    def test_abort_needs_a_bounded_reason(self) -> None:
        with pytest.raises(ValidationError):
            Abort(reason="", by=OPERATOR)
        with pytest.raises(ValidationError):
            Abort(reason="x" * 501, by=OPERATOR)

    def test_reminder_lists_distinct_open_items(self) -> None:
        base: dict[str, Any] = {"tenant": "contoso-poc", "run_id": "run_0007", "kind": "decision"}
        Reminder.model_validate({**base, "keys": ["dec:a:1"], "number": 1})
        with pytest.raises(ValidationError, match="keys"):
            Reminder.model_validate({**base, "keys": ["dec:a:1", "dec:a:1"], "number": 1})
        with pytest.raises(ValidationError):
            Reminder.model_validate({**base, "keys": [], "number": 1})
        with pytest.raises(ValidationError):
            Reminder.model_validate({**base, "keys": ["dec:a:1"], "number": 0})

    def test_abort_reason_is_set_exactly_when_aborted(self) -> None:
        base: dict[str, Any] = {
            "paused": False,
            "domains": 1,
            "domains_done": 1,
            "sets": 1,
            "records": 2,
            "failures": 0,
            "pending_decisions": 0,
        }
        Progress.model_validate({**base, "status": "aborted", "abort_reason": "wrong org"})
        with pytest.raises(ValidationError, match="abort_reason"):
            Progress.model_validate({**base, "status": "aborted", "abort_reason": None})
        with pytest.raises(ValidationError, match="abort_reason"):
            Progress.model_validate({**base, "status": "completed", "abort_reason": "x"})
