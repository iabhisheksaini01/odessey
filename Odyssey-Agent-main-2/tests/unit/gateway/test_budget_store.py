import pytest
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from urmp_contracts.envelopes import ToolErrorCode
from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.rates import BudgetState
from urmp_gateway.storage.budgets import RedisBudgetStore

pytestmark = pytest.mark.unit


def nothing(state: BudgetState) -> None:
    return None


async def test_unreachable_redis_is_a_retryable_rate_limit() -> None:
    # Port 1 on loopback refuses at once; nothing is listening there.
    redis = Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.5, retry=Retry(NoBackoff(), 0))
    try:
        with pytest.raises(GatewayError) as raised:
            await RedisBudgetStore(redis).update("ado.api", nothing)
    finally:
        await redis.aclose()
    assert raised.value.code is ToolErrorCode.RATE_LIMITED
    assert raised.value.retry_after_seconds == 5
    assert raised.value.__cause__ is None
