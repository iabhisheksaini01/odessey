from datetime import timedelta

import pytest
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, RetryState
from urmp_contracts.envelopes import ToolError, ToolErrorCode
from urmp_contracts.errors import (
    ExtractionFailedError,
    GatewayUnavailableError,
    StoreUnavailableError,
)
from urmp_control.temporal.errors import (
    ACTIVITY_RETRY_POLICY,
    activity_error,
    control_error,
    tool_error_of,
)

pytestmark = pytest.mark.unit

Code = ToolErrorCode


def error(code: Code, retry_after: int | None = None) -> ToolError:
    return ToolError(code=code, message=f"{code} happened", retry_after_seconds=retry_after)


class TestActivityError:
    def test_carries_the_code_message_and_tool_error(self) -> None:
        failure = activity_error(error(Code.PROVIDER_5XX), attempt=1)
        assert (failure.type, failure.message) == ("PROVIDER_5XX", "PROVIDER_5XX happened")
        assert failure.details == (error(Code.PROVIDER_5XX).model_dump(mode="json"),)

    @pytest.mark.parametrize(
        "code",
        [
            Code.AUTHZ_DENIED,
            Code.SCHEMA_INVALID,
            Code.SCOPE_DENIED,
            Code.NOT_FOUND,
            Code.CONFLICT,
            Code.CRITICAL_PARTIAL_WRITE,
            Code.PROVIDER_REJECTED,
            Code.UNREADABLE,
        ],
    )
    def test_final_codes_are_not_retried(self, code: Code) -> None:
        failure = activity_error(error(code), attempt=1)
        assert failure.non_retryable
        assert failure.next_retry_delay is None

    def test_rate_limit_waits_exactly_retry_after(self) -> None:
        failure = activity_error(error(Code.RATE_LIMITED, retry_after=37), attempt=1)
        assert not failure.non_retryable
        assert failure.next_retry_delay == timedelta(seconds=37)

    def test_rate_limit_has_no_attempt_limit(self) -> None:
        failure = activity_error(error(Code.RATE_LIMITED, retry_after=5), attempt=500)
        assert not failure.non_retryable

    @pytest.mark.parametrize(("attempt", "seconds"), [(1, 2), (2, 4), (5, 32)])
    def test_provider_errors_back_off(self, attempt: int, seconds: int) -> None:
        failure = activity_error(error(Code.PROVIDER_5XX), attempt=attempt)
        assert not failure.non_retryable
        assert failure.next_retry_delay == timedelta(seconds=seconds)

    @pytest.mark.parametrize(
        ("code", "last"),
        [(Code.PROVIDER_5XX, 6), (Code.AMBIGUOUS_WRITE, 3), (Code.PRECONDITION_FAILED, 10)],
    )
    def test_last_attempt_is_final(self, code: Code, last: int) -> None:
        assert not activity_error(error(code), attempt=last - 1).non_retryable
        final = activity_error(error(code), attempt=last)
        assert final.non_retryable
        assert final.next_retry_delay is None

    def test_ambiguous_write_uses_the_gateway_delay(self) -> None:
        failure = activity_error(error(Code.AMBIGUOUS_WRITE, retry_after=5), attempt=1)
        assert failure.next_retry_delay == timedelta(seconds=5)

    def test_precondition_starts_at_thirty_seconds(self) -> None:
        failure = activity_error(error(Code.PRECONDITION_FAILED), attempt=1)
        assert failure.next_retry_delay == timedelta(seconds=30)


def test_activity_policy_leaves_attempt_limits_to_the_codes() -> None:
    assert (
        RetryPolicy(
            initial_interval=timedelta(seconds=2),
            backoff_coefficient=2.0,
            maximum_interval=timedelta(minutes=5),
            maximum_attempts=0,
        )
        == ACTIVITY_RETRY_POLICY
    )


def activity_failure(cause: BaseException) -> ActivityError:
    failure = ActivityError(
        "activity failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type="call_tool",
        activity_id="1",
        retry_state=RetryState.NON_RETRYABLE_FAILURE,
    )
    failure.__cause__ = cause
    return failure


class TestToolErrorOf:
    def test_reads_the_tool_error_back(self) -> None:
        sent = error(Code.SCOPE_DENIED)
        assert tool_error_of(activity_failure(activity_error(sent, attempt=1))) == sent

    def test_reads_an_application_error_directly(self) -> None:
        sent = error(Code.UNREADABLE)
        assert tool_error_of(activity_error(sent, attempt=1)) == sent

    def test_failure_from_something_else_has_none(self) -> None:
        assert tool_error_of(activity_failure(ApplicationError("boom", type="ValueError"))) is None

    def test_other_application_error_with_details_has_none(self) -> None:
        other = ApplicationError("boom", {"step": 3}, type="ValueError")
        assert tool_error_of(activity_failure(other)) is None

    def test_application_error_without_details_has_none(self) -> None:
        assert tool_error_of(ApplicationError("x", type="PROVIDER_5XX")) is None

    def test_activity_failure_without_a_cause_has_none(self) -> None:
        failure = activity_failure(ApplicationError("x"))
        failure.__cause__ = None
        assert tool_error_of(failure) is None

    def test_other_exceptions_have_none(self) -> None:
        assert tool_error_of(RuntimeError("x")) is None


class TestControlError:
    def test_final_error_is_not_retried(self) -> None:
        failure = control_error(ExtractionFailedError("no records"), attempt=1)
        assert (failure.type, failure.message, failure.non_retryable) == (
            "EXTRACTION_FAILED",
            "no records",
            True,
        )

    # Doc 10, 5.2 "network": 2s doubling to 5min, 6 attempts (ADR-036).
    @pytest.mark.parametrize(("attempt", "seconds"), [(1, 2), (2, 4), (3, 8), (5, 32)])
    def test_outage_retries_like_a_network_error(self, attempt: int, seconds: int) -> None:
        failure = control_error(GatewayUnavailableError("down"), attempt=attempt)
        assert (failure.type, failure.non_retryable) == ("GATEWAY_UNAVAILABLE", False)
        assert failure.next_retry_delay == timedelta(seconds=seconds)

    def test_outage_ends_on_the_sixth_attempt(self) -> None:
        failure = control_error(StoreUnavailableError("db down"), attempt=6)
        assert (failure.type, failure.non_retryable) == ("STORE_UNAVAILABLE", True)

    def test_exception_outside_the_taxonomy_is_retried_and_named_by_type_only(self) -> None:
        error = RuntimeError("connection to host=db.internal user=urmp failed")
        failure = control_error(error, attempt=1)
        assert (failure.type, failure.message, failure.non_retryable) == (
            "INTERNAL",
            "RuntimeError",
            False,
        )
        assert control_error(error, attempt=6).non_retryable
