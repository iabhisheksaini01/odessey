import asyncio
import secrets
from collections.abc import AsyncIterator

import pytest
from gateway_fakes import NOW
from local_stack import ENV_FILE, read_env_file
from redis.asyncio import Redis
from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.creds import CredentialPurpose
from urmp_gateway.pipeline.rates import RATE_LIMITS, Observation, RateLimiter
from urmp_gateway.storage.budgets import STATE_TTL_SECONDS, RedisBudgetStore

pytestmark = pytest.mark.integration

ADO = CredentialPurpose.ADO_API


@pytest.fixture
async def redis() -> AsyncIterator[Redis]:
    client = Redis(host="127.0.0.1", port=6379, password=read_env_file(ENV_FILE)["REDIS_PASSWORD"])
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
async def namespace(redis: Redis) -> AsyncIterator[str]:
    name = f"urmp-test:{secrets.token_hex(6)}"
    try:
        yield name
    finally:
        keys = [key async for key in redis.scan_iter(f"{name}:*")]
        if keys:
            await redis.delete(*keys)


# Replicas that refuse at once: these tests are about what the shared state allows, not the
# wait for budget (ADR-041).
NO_WAIT = RATE_LIMITS.model_copy(update={"budget_wait_seconds": 0})


def replica(redis: Redis, namespace: str) -> RateLimiter:
    return RateLimiter(NO_WAIT, RedisBudgetStore(redis, namespace), lambda: NOW)


async def granted(limiter: RateLimiter) -> bool:
    try:
        await limiter.acquire(ADO, "ado.rest.read")
    except GatewayError:
        return False
    return True


async def test_replicas_share_one_concurrency_limit(redis: Redis, namespace: str) -> None:
    replicas = [replica(redis, namespace) for _ in range(3)]
    results = await asyncio.gather(*(granted(replicas[i % 3]) for i in range(30)))
    assert results.count(True) == 8


async def test_park_seen_by_one_replica_holds_for_all(redis: Redis, namespace: str) -> None:
    first, second = replica(redis, namespace), replica(redis, namespace)
    grant = await first.acquire(ADO, "ado.rest.read")
    await first.release(grant, Observation(429, {"Retry-After": "30"}))
    with pytest.raises(GatewayError) as raised:
        await second.acquire(ADO, "ado.analytics")
    assert raised.value.retry_after_seconds == 30


async def test_budget_keys_expire_when_idle(redis: Redis, namespace: str) -> None:
    limiter = replica(redis, namespace)
    await limiter.release(await limiter.acquire(ADO, "ado.rest.read"), None)
    ttl = await redis.ttl(f"{namespace}:{ADO.value}")
    assert 0 < ttl <= STATE_TTL_SECONDS
