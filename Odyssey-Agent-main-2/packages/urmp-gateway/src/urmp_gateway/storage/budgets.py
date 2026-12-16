import asyncio
from collections.abc import Callable

from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from redis.exceptions import WatchError
from urmp_contracts.envelopes import ToolErrorCode

from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.rates import BudgetState

# Idle budgets expire. GitHub's primary window is an hour, so two hours keeps every live value.
STATE_TTL_SECONDS = 7200
MAX_ATTEMPTS = 20
OUTAGE_RETRY_SECONDS = 5


# Rate budgets shared by every gateway replica (doc 10, 2.5; ADR-014). Each update is an
# optimistic WATCH/MULTI transaction on the credential's key, so the budget logic stays in
# Python, in one place.
class RedisBudgetStore:
    def __init__(self, redis: Redis, namespace: str = "urmp:rate") -> None:
        self._redis = redis
        self._namespace = namespace
        self._locks: dict[str, asyncio.Lock] = {}

    # Nothing has been sent when the budget cannot be read, so an outage is a retryable
    # rate limit; for writes that records a safe "deferred" (ADR-016).
    async def update[R](self, key: str, change: Callable[[BudgetState], R]) -> R:
        try:
            return await self._update(key, change)
        except (RedisConnectionError, RedisTimeoutError):
            raise GatewayError(
                ToolErrorCode.RATE_LIMITED,
                "rate budget store is unavailable",
                retry_after_seconds=OUTAGE_RETRY_SECONDS,
            ) from None

    async def _update[R](self, key: str, change: Callable[[BudgetState], R]) -> R:
        name = f"{self._namespace}:{key}"
        # Coroutines in one process queue here; WATCH only has to settle races between replicas.
        lock = self._locks.setdefault(name, asyncio.Lock())
        async with lock, self._redis.pipeline(transaction=True) as pipe:
            for _ in range(MAX_ATTEMPTS):
                try:
                    await pipe.watch(name)
                    raw = await pipe.get(name)
                    state = BudgetState.model_validate_json(raw) if raw else BudgetState()
                    result = change(state)
                    # redis-py leaves Pipeline.multi unannotated.
                    pipe.multi()  # type: ignore[no-untyped-call]
                    pipe.set(name, state.model_dump_json(), ex=STATE_TTL_SECONDS)
                    await pipe.execute()
                    return result
                except WatchError:
                    continue
        raise GatewayError(ToolErrorCode.RATE_LIMITED, "rate budget is busy", retry_after_seconds=1)
