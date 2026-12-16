from decimal import Decimal

from psycopg import AsyncConnection, OperationalError
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from urmp_contracts.errors import LlmRecordUnavailableError

from urmp_control.llm.records import LlmCall, Spend
from urmp_control.llm.types import CallContext

Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]

_SPEND = """
SELECT
    coalesce(sum(cost_usd), 0),
    count(*) FILTER (WHERE agent = %(agent)s AND attempts > 0),
    coalesce(sum(input_tokens + output_tokens + cache_read_tokens + cache_write_tokens)
        FILTER (WHERE invocation_id = %(invocation_id)s), 0)
FROM control.llm_calls
WHERE tenant = %(tenant)s AND run_id = %(run_id)s
"""

_INSERT = """
INSERT INTO control.llm_calls (
    id, at, tenant, run_id, agent, invocation_id, prompt_version, model_alias, provider,
    model_id, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd,
    latency_ms, attempts, stop_reason, output_sha256, guardrail_action, outcome
) VALUES (
    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
)
"""


# The llm_calls record the LLM gateway budgets from (ADR-029). A database outage is retryable:
# no model call is made while spend cannot be read.
class PostgresLlmCallStore:
    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    async def spend(self, call: CallContext) -> Spend:
        params = {
            "tenant": call.tenant,
            "run_id": call.run_id,
            "agent": call.agent,
            "invocation_id": call.invocation_id,
        }
        try:
            async with self._pool.connection() as conn:
                cursor = await conn.execute(_SPEND, params)
                row = await cursor.fetchone()
        except OperationalError as error:
            raise LlmRecordUnavailableError(f"llm_calls: {type(error).__name__}") from None
        if row is None:
            raise LlmRecordUnavailableError("llm_calls: spend query returned no row")
        usd, calls, tokens = row
        return Spend(run_usd=Decimal(usd), agent_calls=int(calls), invocation_tokens=int(tokens))

    async def record(self, row: LlmCall) -> None:
        values = (
            row.id,
            row.at,
            row.tenant,
            row.run_id,
            row.agent,
            row.invocation_id,
            row.prompt_version,
            row.model_alias,
            row.provider,
            row.model_id,
            row.usage.input_tokens,
            row.usage.output_tokens,
            row.usage.cache_read_tokens,
            row.usage.cache_write_tokens,
            row.cost_usd,
            row.latency_ms,
            row.attempts,
            row.stop_reason,
            row.output_sha256,
            row.guardrail_action,
            row.outcome,
        )
        try:
            async with self._pool.connection() as conn:
                await conn.execute(_INSERT, values)
        except OperationalError as error:
            raise LlmRecordUnavailableError(f"llm_calls: {type(error).__name__}") from None
