from datetime import timedelta

from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError
from urmp_contracts.envelopes import ToolError, ToolErrorCode
from urmp_contracts.errors import UrmpError
from urmp_contracts.tool_errors import NETWORK_RETRY, TOOL_ERROR_POLICIES, RetryRule

# Temporal's maximum_attempts applies to every failure of an activity, so it cannot hold a
# limit per error code. activity_error and control_error apply those limits and set each delay
# (ADR-023, ADR-036); this policy spaces retries only of failures neither of them raised, such
# as a timed-out attempt, and the workflow's schedule_to_close bounds the whole activity.
ACTIVITY_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=0,
)


# What an activity raises when a gateway call returns an error. attempt is
# activity.info().attempt, which counts from 1.
def activity_error(error: ToolError, attempt: int) -> ApplicationError:
    rule = TOOL_ERROR_POLICIES[error.code].retry
    details = error.model_dump(mode="json")
    return _retried(
        error.message, error.code.value, rule, attempt, error.retry_after_seconds, details
    )


def _retried(
    message: str,
    code: str,
    rule: RetryRule | None,
    attempt: int,
    retry_after: int | None,
    *details: object,
) -> ApplicationError:
    if rule is None or (rule.max_attempts is not None and attempt >= rule.max_attempts):
        return ApplicationError(message, *details, type=code, non_retryable=True)
    delay = timedelta(seconds=rule.delay_seconds(attempt, retry_after))
    return ApplicationError(message, *details, type=code, next_retry_delay=delay)


# Workflow side: the gateway error behind a failed activity, or None when something else
# failed. The escalation for it is TOOL_ERROR_POLICIES[error.code].escalation.
def tool_error_of(failure: BaseException) -> ToolError | None:
    cause = failure.__cause__ if isinstance(failure, ActivityError) else failure
    if not isinstance(cause, ApplicationError) or cause.type not in ToolErrorCode:
        return None
    if not cause.details:
        return None
    return ToolError.model_validate(cause.details[0])


# Any other failure of an activity (doc 10, 5.2 "network"; ADR-036). A final error from the
# taxonomy ends the activity; a retryable one is an outage and follows NETWORK_RETRY. The
# taxonomy's messages carry no secrets. An exception outside it is a bug or a library's network
# error: it retries the same way, as INTERNAL, named by its type only, since its message may
# hold a host, a DSN or provider text.
def control_error(error: BaseException, attempt: int) -> ApplicationError:
    if isinstance(error, UrmpError):
        rule = NETWORK_RETRY if error.retryable else None
        return _retried(str(error), error.code, rule, attempt, None)
    return _retried(type(error).__name__, UrmpError.code, NETWORK_RETRY, attempt, None)
