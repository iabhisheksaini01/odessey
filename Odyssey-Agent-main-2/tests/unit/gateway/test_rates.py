import asyncio
from collections.abc import Awaitable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest
from gateway_fakes import NOW, SPECS
from urmp_contracts.envelopes import ToolErrorCode
from urmp_contracts.errors import ConfigError
from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.creds import CredentialPurpose
from urmp_gateway.pipeline.rates import (
    RATE_LIMITS,
    Grant,
    InMemoryBudgetStore,
    Observation,
    RateLimiter,
    RateLimits,
    check_endpoint_classes,
)
from urmp_gateway.registry import ToolRegistry

pytestmark = pytest.mark.unit

ADO = CredentialPurpose.ADO_API
GITHUB = CredentialPurpose.GITHUB_API
READ, ANALYTICS, WRITE = "ado.rest.read", "ado.analytics", "ado.rest.write"
GH_READ, GH_GRAPHQL, GH_WRITE = "github.rest.read", "github.graphql", "github.rest.write"


class Clock:
    def __init__(self) -> None:
        self.now = NOW
        self.slept: list[float] = []

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)

    # Yields, so a request held elsewhere can be released while one waits.
    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.advance(seconds)
        await asyncio.sleep(0)


# No wait for the budget, unless a test is about it: these tests are about what is refused.
def limiter(clock: Clock | None = None, rate_limits: RateLimits | None = None) -> RateLimiter:
    clock = clock or Clock()
    chosen = rate_limits or limits(budget_wait_seconds=0)
    return RateLimiter(chosen, InMemoryBudgetStore(), clock, sleep=clock.sleep)


def limits(**changes: Any) -> RateLimits:
    raw = RATE_LIMITS.model_dump()
    for path, value in changes.items():
        node = raw
        *parents, leaf = path.split("__")
        for name in parents:
            node = node[name.replace("_dot_", ".")]
        node[leaf] = value
    return RateLimits.model_validate(raw)


async def call(
    lim: RateLimiter, credential: CredentialPurpose, ec: str, obs: Observation | None = None
) -> Grant:
    grant = await lim.acquire(credential, ec)
    await lim.release(grant, obs or Observation(200, {}))
    return grant


async def retry_after(pending: Awaitable[object]) -> int:
    with pytest.raises(GatewayError) as raised:
        await pending
    assert raised.value.code is ToolErrorCode.RATE_LIMITED
    assert raised.value.retry_after_seconds is not None
    raised.value.to_tool_error()
    return raised.value.retry_after_seconds


class TestLimitsConfig:
    def test_packaged_limits_match_doc_10(self) -> None:
        assert RATE_LIMITS.ado.global_tstu.window_seconds == 300
        assert RATE_LIMITS.ado.global_tstu.budget == 180
        assert RATE_LIMITS.ado.endpoint_classes[ANALYTICS].weight == 5
        assert RATE_LIMITS.ado.endpoint_classes[READ].concurrency == 8
        assert RATE_LIMITS.github.secondary.max_concurrency == 10
        assert RATE_LIMITS.github.secondary.content_create_per_minute == 60
        assert RATE_LIMITS.github.endpoint_classes[GH_GRAPHQL].resource == "graphql"
        assert RATE_LIMITS.github.endpoint_classes[GH_WRITE].counts_as_content_create

    def test_a_request_waits_a_few_seconds_for_the_budget_at_most(self) -> None:
        assert 0 < RATE_LIMITS.budget_wait_seconds <= 15

    def test_weight_above_the_budget_is_refused(self) -> None:
        with pytest.raises(ValueError, match="weight"):
            limits(ado__endpoint_classes__ado_dot_analytics__weight=181)

    @pytest.mark.parametrize(
        ("provider", "name"), [("ado", "github.rest.read"), ("github", "ado.rest.read")]
    )
    def test_endpoint_class_must_belong_to_its_provider(self, provider: str, name: str) -> None:
        raw = RATE_LIMITS.model_dump()
        classes = raw[provider]["endpoint_classes"]
        classes[name] = next(iter(classes.values()))
        with pytest.raises(ValueError, match=name):
            RateLimits.model_validate(raw)

    def test_unknown_fields_are_refused(self) -> None:
        raw = RATE_LIMITS.model_dump()
        raw["github"]["secondary"]["headers"] = ["x-ratelimit-limit"]
        with pytest.raises(ValueError, match="headers"):
            RateLimits.model_validate(raw)

    def test_every_fake_tool_endpoint_class_is_configured(self) -> None:
        check_endpoint_classes(ToolRegistry.from_specs(SPECS), RATE_LIMITS)

    def test_tool_with_an_unconfigured_endpoint_class_is_refused(self) -> None:
        odd = replace(SPECS[0], endpoint_class="ado.rest.bulk_read")
        with pytest.raises(ConfigError, match=r"ado\.rest\.bulk_read"):
            check_endpoint_classes(ToolRegistry.from_specs((odd,)), RATE_LIMITS)


# A tool that makes many requests cannot finish if each refusal sends the caller back to the
# start while the budget refills one request at a time; so a request waits for its own budget,
# briefly, before RATE_LIMITED.
class TestBudgetWait:
    async def test_a_request_waits_for_the_budget_to_refill(self) -> None:
        clock = Clock()
        lim = limiter(clock, limits(budget_wait_seconds=10))
        for _ in range(180):
            await call(lim, ADO, READ)
        await call(lim, ADO, READ)
        assert sum(clock.slept) == pytest.approx(1 / 0.6)

    async def test_a_wait_longer_than_allowed_is_refused_without_waiting(self) -> None:
        clock = Clock()
        lim = limiter(clock, limits(budget_wait_seconds=5))
        for _ in range(180):
            await call(lim, ADO, READ)
        assert await retry_after(lim.acquire(ADO, ANALYTICS)) == 9
        assert clock.slept == []

    async def test_a_request_waits_for_a_concurrency_slot(self) -> None:
        clock = Clock()
        lim = limiter(clock, limits(budget_wait_seconds=10))
        held = [await lim.acquire(ADO, ANALYTICS) for _ in range(2)]
        waiting = asyncio.ensure_future(lim.acquire(ADO, ANALYTICS))
        await asyncio.sleep(0)
        await lim.release(held[0], Observation(200, {}))
        await waiting
        assert clock.slept

    async def test_a_provider_park_is_not_waited_out(self) -> None:
        clock = Clock()
        lim = limiter(clock, limits(budget_wait_seconds=10))
        await call(lim, ADO, READ, Observation(429, {"retry-after": "3"}, rate_limited=True))
        assert await retry_after(lim.acquire(ADO, READ)) == 3
        assert clock.slept == []


class TestAdoBudget:
    async def test_budget_allows_its_weight_then_refuses(self) -> None:
        lim = limiter()
        for _ in range(180):
            await call(lim, ADO, READ)
        # 180 per 300 s refills 0.6 per second, so one more unit takes 2 s.
        assert await retry_after(lim.acquire(ADO, READ)) == 2

    async def test_retry_after_rounds_up(self) -> None:
        lim = limiter()
        for _ in range(180):
            await call(lim, ADO, READ)
        # Five units at 0.6 per second take 8.33 s; rounding down would retry too early.
        assert await retry_after(lim.acquire(ADO, ANALYTICS)) == 9

    async def test_heavier_classes_use_more_of_the_shared_budget(self) -> None:
        lim = limiter()
        for _ in range(36):
            await call(lim, ADO, ANALYTICS)
        await retry_after(lim.acquire(ADO, READ))

    async def test_budget_refills_over_the_window_up_to_its_size(self) -> None:
        clock = Clock()
        lim = limiter(clock)
        for _ in range(180):
            await call(lim, ADO, READ)
        clock.advance(600)
        for _ in range(180):
            await call(lim, ADO, READ)
        await retry_after(lim.acquire(ADO, READ))

    async def test_concurrency_is_limited_per_endpoint_class(self) -> None:
        lim = limiter()
        open_grants = [await lim.acquire(ADO, READ) for _ in range(8)]
        assert await retry_after(lim.acquire(ADO, READ)) == 1
        await call(lim, ADO, ANALYTICS)
        await lim.release(open_grants[0], None)
        await lim.acquire(ADO, READ)

    async def test_refused_request_does_not_use_budget(self) -> None:
        lim = limiter(Clock())
        for _ in range(8):
            await lim.acquire(ADO, READ)
        for _ in range(50):
            await retry_after(lim.acquire(ADO, READ))
        for _ in range(172 // 5):
            await call(lim, ADO, ANALYTICS)

    async def test_abandoned_lease_expires(self) -> None:
        clock = Clock()
        lim = limiter(clock)
        for _ in range(8):
            await lim.acquire(ADO, READ)
        clock.advance(120)
        await lim.acquire(ADO, READ)

    async def test_retry_after_parks_every_class(self) -> None:
        clock = Clock()
        lim = limiter(clock)
        await call(lim, ADO, READ, Observation(429, {"Retry-After": "30"}))
        assert await retry_after(lim.acquire(ADO, ANALYTICS)) == 30
        clock.advance(30)
        await lim.acquire(ADO, ANALYTICS)

    async def test_retry_after_on_a_success_also_parks(self) -> None:
        lim = limiter()
        await call(lim, ADO, READ, Observation(200, {"Retry-After": "5"}))
        assert await retry_after(lim.acquire(ADO, READ)) == 5

    async def test_429_without_retry_after_parks_for_the_default(self) -> None:
        lim = limiter()
        await call(lim, ADO, READ, Observation(429, {}))
        assert await retry_after(lim.acquire(ADO, READ)) == 60

    async def test_shorter_retry_after_does_not_shorten_a_park(self) -> None:
        lim = limiter()
        await call(lim, ADO, READ, Observation(429, {"Retry-After": "30"}))
        grant = Grant(ADO, READ, "stale")
        await lim.release(grant, Observation(429, {"Retry-After": "5"}))
        assert await retry_after(lim.acquire(ADO, READ)) == 30

    async def test_remaining_header_scales_the_budget_down(self) -> None:
        lim = limiter()
        headers = {"X-RateLimit-Limit": "200", "X-RateLimit-Remaining": "20"}
        await call(lim, ADO, READ, Observation(200, headers))
        for _ in range(18):
            await call(lim, ADO, READ)
        await retry_after(lim.acquire(ADO, READ))

    async def test_delay_header_drains_the_budget(self) -> None:
        lim = limiter()
        await call(lim, ADO, READ, Observation(200, {"X-RateLimit-Delay": "0.250"}))
        await retry_after(lim.acquire(ADO, READ))

    @pytest.mark.parametrize(
        "headers",
        [
            {"Retry-After": "soon"},
            {"Retry-After": "-5"},
            {"X-RateLimit-Remaining": "x", "X-RateLimit-Limit": "200"},
            {"X-RateLimit-Remaining": "5", "X-RateLimit-Limit": "0"},
            {"X-RateLimit-Delay": "nan"},
        ],
    )
    async def test_unreadable_headers_are_ignored(self, headers: dict[str, str]) -> None:
        lim = limiter()
        await call(lim, ADO, READ, Observation(200, headers))
        await call(lim, ADO, READ)


class TestGitHubBudget:
    async def test_unknown_primary_limit_allows_calls(self) -> None:
        lim = limiter()
        for _ in range(20):
            await call(lim, GITHUB, GH_READ)

    async def test_exhausted_primary_limit_waits_for_its_reset(self) -> None:
        clock = Clock()
        lim = limiter(clock)
        reset = int(clock.now.timestamp()) + 100
        headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(reset)}
        await call(lim, GITHUB, GH_READ, Observation(200, headers))
        assert await retry_after(lim.acquire(GITHUB, GH_READ)) == 100
        await call(lim, GITHUB, GH_GRAPHQL)
        clock.advance(100)
        await call(lim, GITHUB, GH_READ)

    async def test_remaining_is_counted_down_between_responses(self) -> None:
        lim = limiter()
        reset = int(NOW.timestamp()) + 3600
        headers = {"x-ratelimit-remaining": "1", "x-ratelimit-reset": str(reset)}
        await call(lim, GITHUB, GH_READ, Observation(200, headers))
        await lim.acquire(GITHUB, GH_READ)
        await retry_after(lim.acquire(GITHUB, GH_READ))

    async def test_resource_header_picks_the_bucket(self) -> None:
        lim = limiter()
        reset = int(NOW.timestamp()) + 60
        headers = {
            "x-ratelimit-remaining": "0",
            "x-ratelimit-reset": str(reset),
            "x-ratelimit-resource": "graphql",
        }
        await call(lim, GITHUB, GH_READ, Observation(200, headers))
        await call(lim, GITHUB, GH_READ)
        await retry_after(lim.acquire(GITHUB, GH_GRAPHQL))

    async def test_concurrency_is_limited_across_classes(self) -> None:
        lim = limiter()
        for _ in range(5):
            await lim.acquire(GITHUB, GH_READ)
        for _ in range(5):
            await lim.acquire(GITHUB, GH_GRAPHQL)
        assert await retry_after(lim.acquire(GITHUB, GH_WRITE)) == 1

    async def test_content_creation_is_limited_per_minute(self) -> None:
        clock = Clock()
        lim = limiter(clock)
        for _ in range(60):
            await call(lim, GITHUB, GH_WRITE)
        assert await retry_after(lim.acquire(GITHUB, GH_WRITE)) == 1
        await call(lim, GITHUB, GH_READ)
        clock.advance(1)
        await call(lim, GITHUB, GH_WRITE)

    # GitHub counts content creation for requests that create or change content, not for reads
    # (ADR-068): a write tool's own lookups and read-backs are billed as reads.
    async def test_a_write_tools_reads_spend_no_content_budget(self) -> None:
        lim = limiter()
        for _ in range(60):
            await call(lim, GITHUB, GH_WRITE)
        grant = await lim.acquire(GITHUB, GH_WRITE, reading=True)
        await lim.release(grant, Observation(200, {}))
        assert await retry_after(lim.acquire(GITHUB, GH_WRITE)) == 1

    def test_a_class_reads_as_a_class_that_creates_nothing(self) -> None:
        assert RATE_LIMITS.github.endpoint_classes[GH_WRITE].reads_as == GH_READ
        with pytest.raises(ValueError, match="reads_as"):
            limits(github__endpoint_classes__github_dot_rest_dot_write__reads_as=GH_WRITE)
        with pytest.raises(ValueError, match="reads_as"):
            limits(github__endpoint_classes__github_dot_rest_dot_write__reads_as="github.none")

    async def test_secondary_limit_with_retry_after_parks(self) -> None:
        lim = limiter()
        obs = Observation(403, {"retry-after": "30"}, rate_limited=True)
        await call(lim, GITHUB, GH_WRITE, obs)
        assert await retry_after(lim.acquire(GITHUB, GH_READ)) == 30

    async def test_secondary_limit_without_retry_after_parks_for_the_default(self) -> None:
        lim = limiter()
        obs = Observation(403, {"x-ratelimit-remaining": "4000"}, rate_limited=True)
        await call(lim, GITHUB, GH_WRITE, obs)
        assert await retry_after(lim.acquire(GITHUB, GH_READ)) == 60

    async def test_permission_403_does_not_park(self) -> None:
        lim = limiter()
        await call(lim, GITHUB, GH_WRITE, Observation(403, {}))
        await call(lim, GITHUB, GH_READ)

    async def test_primary_limit_429_waits_for_reset_instead_of_parking(self) -> None:
        lim = limiter()
        reset = int(NOW.timestamp()) + 10
        headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(reset)}
        await call(lim, GITHUB, GH_READ, Observation(429, headers))
        assert await retry_after(lim.acquire(GITHUB, GH_READ)) == 10
        await call(lim, GITHUB, GH_GRAPHQL)


class TestRateLimiter:
    async def test_credentials_have_separate_budgets(self) -> None:
        lim = limiter()
        await call(lim, GITHUB, GH_READ, Observation(429, {"retry-after": "30"}))
        await call(lim, CredentialPurpose.GITHUB_GEI, GH_READ)

    async def test_unknown_endpoint_class_is_a_config_error(self) -> None:
        with pytest.raises(ConfigError, match=r"ado\.rest\.bulk"):
            await limiter().acquire(ADO, "ado.rest.bulk")

    async def test_endpoint_class_of_another_provider_is_a_config_error(self) -> None:
        with pytest.raises(ConfigError, match=r"github\.rest\.read"):
            await limiter().acquire(ADO, GH_READ)

    async def test_release_without_a_response_frees_the_lease(self) -> None:
        lim = limiter()
        for _ in range(8):
            await lim.release(await lim.acquire(ADO, READ), None)
        await lim.acquire(ADO, READ)

    async def test_releasing_twice_is_harmless(self) -> None:
        lim = limiter()
        grant = await lim.acquire(ADO, READ)
        await lim.release(grant, None)
        await lim.release(grant, None)

    async def test_message_names_the_limit_not_the_caller(self) -> None:
        lim = limiter()
        await call(lim, ADO, READ, Observation(429, {"Retry-After": "9"}))
        with pytest.raises(GatewayError, match=r"ado\.api is parked"):
            await lim.acquire(ADO, READ)
