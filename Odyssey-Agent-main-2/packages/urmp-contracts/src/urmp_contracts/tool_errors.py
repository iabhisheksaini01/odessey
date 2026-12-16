from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Annotated, Self

from pydantic import Field, model_validator

from urmp_contracts import errors
from urmp_contracts.base import ContractModel

Positive = Annotated[int, Field(gt=0)]
BACKOFF = 2


class ToolErrorCode(StrEnum):
    AUTHZ_DENIED = "AUTHZ_DENIED"
    SCHEMA_INVALID = "SCHEMA_INVALID"
    SCOPE_DENIED = "SCOPE_DENIED"
    RATE_LIMITED = "RATE_LIMITED"
    NOT_FOUND = "NOT_FOUND"
    CONFLICT = "CONFLICT"
    AMBIGUOUS_WRITE = "AMBIGUOUS_WRITE"
    CRITICAL_PARTIAL_WRITE = "CRITICAL_PARTIAL_WRITE"
    PROVIDER_5XX = "PROVIDER_5XX"
    PROVIDER_REJECTED = "PROVIDER_REJECTED"
    PRECONDITION_FAILED = "PRECONDITION_FAILED"
    UNREADABLE = "UNREADABLE"
    # What a write would send differs from what was approved (doc 10, 12.1; ADR-067).
    MANIFEST_MISMATCH = "MANIFEST_MISMATCH"


# What a run does with an error that is not retried, or still fails after its last attempt.
class Escalation(StrEnum):
    CRITICAL = "critical"  # critical finding: the level holds for a human
    RECOVERABLE = "recoverable"  # recoverable finding: the remediation loop (doc 10, 13.4)
    RECONCILE = "reconcile"  # back to the reconciler, then a human decision
    CHECKLIST = "checklist"  # a manual checklist item
    CALLER = "caller"  # the caller decides: a missing resource can be the expected answer
    NONE = "none"  # retried until the activity's schedule_to_close


# max_attempts counts the first call, as Temporal does; None means until schedule_to_close.
class RetryRule(ContractModel):
    initial_seconds: Positive
    maximum_seconds: Positive
    max_attempts: Annotated[int, Field(ge=2)] | None = None

    @model_validator(mode="after")
    def _cap_covers_the_first_delay(self) -> Self:
        if self.maximum_seconds < self.initial_seconds:
            raise ValueError("maximum_seconds must be at least initial_seconds")
        return self

    # The provider's own Retry-After, when the gateway passed one on, beats the backoff.
    def delay_seconds(self, attempt: int, retry_after: int | None) -> int:
        if attempt < 1:
            raise ValueError("attempt counts from 1")
        if retry_after is not None:
            return retry_after
        backoff = int(BACKOFF ** (attempt - 1))
        return min(self.maximum_seconds, self.initial_seconds * backoff)


class ErrorPolicy(ContractModel):
    retry: RetryRule | None
    escalation: Escalation
    security: bool = False


def _retry(initial: int, maximum: int, attempts: int | None = None) -> RetryRule:
    return RetryRule(initial_seconds=initial, maximum_seconds=maximum, max_attempts=attempts)


def _final(escalation: Escalation, *, security: bool = False) -> ErrorPolicy:
    return ErrorPolicy(retry=None, escalation=escalation, security=security)


# Doc 10, 5.2 "PROVIDER_5XX, network". The control plane's own retryable errors are outages of
# something it depends on (gateway, database, model, secret store), so they share the rule
# (ADR-036).
NETWORK_RETRY = _retry(2, 300, 6)

# Doc 10, 2.12, with the retry limits of 5.2 (ADR-023). RATE_LIMITED always carries
# retry_after, so its backoff is only a fallback.
TOOL_ERROR_POLICIES: Mapping[ToolErrorCode, ErrorPolicy] = MappingProxyType(
    {
        ToolErrorCode.AUTHZ_DENIED: _final(Escalation.CRITICAL, security=True),
        ToolErrorCode.SCHEMA_INVALID: _final(Escalation.RECOVERABLE),
        ToolErrorCode.SCOPE_DENIED: _final(Escalation.CRITICAL),
        ToolErrorCode.RATE_LIMITED: ErrorPolicy(retry=_retry(1, 3600), escalation=Escalation.NONE),
        ToolErrorCode.NOT_FOUND: _final(Escalation.CALLER),
        ToolErrorCode.CONFLICT: _final(Escalation.RECONCILE),
        # The gateway reads back before it resends (ADR-016).
        ToolErrorCode.AMBIGUOUS_WRITE: ErrorPolicy(
            retry=_retry(2, 300, 3), escalation=Escalation.CRITICAL
        ),
        ToolErrorCode.CRITICAL_PARTIAL_WRITE: _final(Escalation.CRITICAL),
        ToolErrorCode.PROVIDER_5XX: ErrorPolicy(
            retry=NETWORK_RETRY, escalation=Escalation.RECOVERABLE
        ),
        ToolErrorCode.PROVIDER_REJECTED: _final(Escalation.RECOVERABLE),
        ToolErrorCode.PRECONDITION_FAILED: ErrorPolicy(
            retry=_retry(30, 600, 10), escalation=Escalation.RECOVERABLE
        ),
        ToolErrorCode.UNREADABLE: _final(Escalation.CHECKLIST),
        ToolErrorCode.MANIFEST_MISMATCH: _final(Escalation.CRITICAL),
    }
)

RETRYABLE_TOOL_ERRORS: Mapping[ToolErrorCode, bool] = MappingProxyType(
    {code: policy.retry is not None for code, policy in TOOL_ERROR_POLICIES.items()}
)


# The code DiscoverDomain records when an activity ran out of time across all its attempts.
ACTIVITY_TIMEOUT = "ACTIVITY_TIMEOUT"


def _taxonomy() -> list[type[errors.UrmpError]]:
    return [
        value
        for value in vars(errors).values()
        if isinstance(value, type) and issubclass(value, errors.UrmpError)
    ]


# Escalations of control-plane codes (ADR-036). An outage that outlasted NETWORK_RETRY goes to
# the remediation loop, like a provider 5xx; anything not listed holds for a human.
CONTROL_ESCALATIONS: Mapping[str, Escalation] = MappingProxyType(
    {
        **{error.code: Escalation.RECOVERABLE for error in _taxonomy() if error.retryable},
        errors.ExtractionFailedError.code: Escalation.RECOVERABLE,
        errors.EntityConflictError.code: Escalation.RECONCILE,
        ACTIVITY_TIMEOUT: Escalation.RECOVERABLE,
    }
)


def escalation_of(code: str) -> Escalation:
    if code in ToolErrorCode:
        return TOOL_ERROR_POLICIES[ToolErrorCode(code)].escalation
    return CONTROL_ESCALATIONS.get(code, Escalation.CRITICAL)
