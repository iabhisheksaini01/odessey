import pytest
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    RetryState,
    TimeoutError,
    TimeoutType,
)
from urmp_contracts.discovery import EntityInvocation, invocation_id
from urmp_control.temporal.workflows import entity_failure

pytestmark = pytest.mark.unit

# What DiscoverDomain records when an extraction ends without a result: the code, and the
# escalation the code leads to (doc 10, 5.2; ADR-036).
SKILL = "azure-devops/code.repo@0.2.0"
SCOPE = {"project": "alpha"}
INVOCATION = EntityInvocation(
    tenant="contoso-poc",
    run_id="run_0007",
    pack="urmp-skills@0.4.0",
    skill=SKILL,
    mode="deterministic",
    scope=SCOPE,
    invocation_id=invocation_id(SKILL, SCOPE),
)


def failed(cause: BaseException) -> ActivityError:
    error = ActivityError(
        "activity failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="w",
        activity_type="extract_entity",
        activity_id="1",
        retry_state=RetryState.NON_RETRYABLE_FAILURE,
    )
    error.__cause__ = cause
    return error


def test_application_error_keeps_its_code_and_escalation() -> None:
    failure = entity_failure(INVOCATION, failed(ApplicationError("no", type="SCOPE_DENIED")))
    assert (failure.code, failure.escalation, failure.message) == ("SCOPE_DENIED", "critical", "no")


def test_attempts_that_ran_out_of_time_are_a_timeout() -> None:
    timeout = TimeoutError(
        "timed out", type=TimeoutType.SCHEDULE_TO_CLOSE, last_heartbeat_details=[]
    )
    failure = entity_failure(INVOCATION, failed(timeout))
    assert (failure.code, failure.escalation) == ("ACTIVITY_TIMEOUT", "recoverable")


def test_any_other_cause_is_internal_and_held_for_a_human() -> None:
    failure = entity_failure(INVOCATION, failed(RuntimeError("x")))
    assert (failure.code, failure.escalation) == ("INTERNAL", "critical")
