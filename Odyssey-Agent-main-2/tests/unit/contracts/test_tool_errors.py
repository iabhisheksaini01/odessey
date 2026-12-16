import pytest
from urmp_contracts.envelopes import RETRYABLE_TOOL_ERRORS, ToolError, ToolErrorCode
from urmp_contracts.errors import UrmpError
from urmp_contracts.tool_errors import (
    NETWORK_RETRY,
    TOOL_ERROR_POLICIES,
    Escalation,
    RetryRule,
    escalation_of,
)

pytestmark = pytest.mark.unit

Code = ToolErrorCode


def test_every_code_has_a_policy() -> None:
    assert set(TOOL_ERROR_POLICIES) == set(ToolErrorCode)


def test_retryable_flag_comes_from_the_policy_table() -> None:
    assert {c: p.retry is not None for c, p in TOOL_ERROR_POLICIES.items()} == dict(
        RETRYABLE_TOOL_ERRORS
    )


# Doc 10, 2.12 (the Temporal and finding columns) with the limits of 5.2.
@pytest.mark.parametrize(
    ("code", "retry", "escalation"),
    [
        (Code.AUTHZ_DENIED, None, Escalation.CRITICAL),
        (Code.SCHEMA_INVALID, None, Escalation.RECOVERABLE),
        (Code.SCOPE_DENIED, None, Escalation.CRITICAL),
        (Code.RATE_LIMITED, RetryRule(initial_seconds=1, maximum_seconds=3600), Escalation.NONE),
        (Code.NOT_FOUND, None, Escalation.CALLER),
        (Code.CONFLICT, None, Escalation.RECONCILE),
        (
            Code.AMBIGUOUS_WRITE,
            RetryRule(initial_seconds=2, maximum_seconds=300, max_attempts=3),
            Escalation.CRITICAL,
        ),
        (Code.CRITICAL_PARTIAL_WRITE, None, Escalation.CRITICAL),
        (
            Code.PROVIDER_5XX,
            RetryRule(initial_seconds=2, maximum_seconds=300, max_attempts=6),
            Escalation.RECOVERABLE,
        ),
        (Code.PROVIDER_REJECTED, None, Escalation.RECOVERABLE),
        (
            Code.PRECONDITION_FAILED,
            RetryRule(initial_seconds=30, maximum_seconds=600, max_attempts=10),
            Escalation.RECOVERABLE,
        ),
        (Code.UNREADABLE, None, Escalation.CHECKLIST),
        # Doc 10, 12.4: hold the level for a human, no auto-fix.
        (Code.MANIFEST_MISMATCH, None, Escalation.CRITICAL),
    ],
)
def test_policy_per_code(code: Code, retry: RetryRule | None, escalation: Escalation) -> None:
    policy = TOOL_ERROR_POLICIES[code]
    assert (policy.retry, policy.escalation) == (retry, escalation)


def test_only_authz_denied_is_a_security_finding() -> None:
    assert {c for c, p in TOOL_ERROR_POLICIES.items() if p.security} == {Code.AUTHZ_DENIED}


def test_rate_limits_retry_until_the_activity_deadline() -> None:
    rule = TOOL_ERROR_POLICIES[Code.RATE_LIMITED].retry
    assert rule is not None
    assert rule.max_attempts is None


class TestDelay:
    RULE = RetryRule(initial_seconds=2, maximum_seconds=300, max_attempts=6)

    @pytest.mark.parametrize(("attempt", "seconds"), [(1, 2), (2, 4), (3, 8), (5, 32), (9, 300)])
    def test_doubles_from_the_first_delay_up_to_the_cap(self, attempt: int, seconds: int) -> None:
        assert self.RULE.delay_seconds(attempt, retry_after=None) == seconds

    def test_provider_retry_after_wins(self) -> None:
        assert self.RULE.delay_seconds(1, retry_after=45) == 45

    def test_retry_after_is_not_capped(self) -> None:
        assert self.RULE.delay_seconds(1, retry_after=900) == 900

    def test_attempts_count_from_one(self) -> None:
        with pytest.raises(ValueError, match="attempt"):
            self.RULE.delay_seconds(0, retry_after=None)


@pytest.mark.parametrize(
    "fields",
    [
        {"initial_seconds": 0, "maximum_seconds": 1},
        {"initial_seconds": 10, "maximum_seconds": 5},
        {"initial_seconds": 1, "maximum_seconds": 5, "max_attempts": 1},
    ],
)
def test_retry_rule_limits(fields: dict[str, int]) -> None:
    with pytest.raises(ValueError, match=r"seconds|attempts"):
        RetryRule.model_validate(fields)


def test_tool_error_still_takes_retryable_from_the_code() -> None:
    error = ToolError(code=Code.PROVIDER_5XX, message="upstream")
    assert error.retryable is True


# The taxonomy only. GatewayToolFailedError, in the control package, is retryable too, but it
# carries a gateway error whose own policy applies (activity_error).
def _all_subclasses(cls: type[UrmpError]) -> list[type[UrmpError]]:
    found: list[type[UrmpError]] = []
    for sub in cls.__subclasses__():
        if sub.__module__ == UrmpError.__module__:
            found += [sub, *_all_subclasses(sub)]
    return found


# Doc 10, 5.2 "PROVIDER_5XX, network": errors raised in the control plane itself, which are
# all outages of something it depends on, retry like a provider 5xx (ADR-036).
def test_network_rule_is_the_provider_5xx_rule() -> None:
    assert RetryRule(initial_seconds=2, maximum_seconds=300, max_attempts=6) == NETWORK_RETRY
    assert TOOL_ERROR_POLICIES[Code.PROVIDER_5XX].retry == NETWORK_RETRY


def test_every_retryable_control_error_is_an_outage() -> None:
    retryable = [c for c in _all_subclasses(UrmpError) if c.retryable]
    assert retryable
    for error in retryable:
        assert error.__name__.endswith(("UnavailableError", "RateLimitedError")), error


class TestEscalationOf:
    @pytest.mark.parametrize("code", list(Code))
    def test_gateway_codes_follow_their_policy(self, code: Code) -> None:
        assert escalation_of(code.value) == TOOL_ERROR_POLICIES[code].escalation

    def test_an_outage_that_outlasts_its_retries_is_recoverable(self) -> None:
        for error in _all_subclasses(UrmpError):
            if error.retryable:
                assert escalation_of(error.code) == Escalation.RECOVERABLE, error.code

    @pytest.mark.parametrize(
        ("code", "escalation"),
        [
            ("EXTRACTION_FAILED", Escalation.RECOVERABLE),
            ("ENTITY_CONFLICT", Escalation.RECONCILE),
            ("ACTIVITY_TIMEOUT", Escalation.RECOVERABLE),
        ],
    )
    def test_control_codes(self, code: str, escalation: Escalation) -> None:
        assert escalation_of(code) == escalation

    @pytest.mark.parametrize(
        "code", ["CONFIG_INVALID", "PAYLOAD_TOO_LARGE", "GATEWAY_REFUSED", "INTERNAL", "NEW_CODE"]
    )
    def test_anything_else_holds_for_a_human(self, code: str) -> None:
        assert escalation_of(code) == Escalation.CRITICAL
