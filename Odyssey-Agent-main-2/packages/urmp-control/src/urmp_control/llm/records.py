from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from urmp_contracts.envelopes import ModelAlias

from urmp_control.llm.types import CallContext, GuardrailAction, StopReason, Usage


# One row of control.llm_calls (doc 10, storage schema 4; ADR-029): every model call the
# gateway makes or refuses. outcome is "ok" or "error:<CODE>"; attempts is 0 when nothing was
# sent.
@dataclass(frozen=True, slots=True)
class LlmCall:
    id: str
    at: datetime
    tenant: str
    run_id: str
    agent: str
    invocation_id: str
    prompt_version: str
    model_alias: ModelAlias
    provider: str
    model_id: str
    usage: Usage
    cost_usd: Decimal
    latency_ms: int
    attempts: int
    stop_reason: StopReason | None
    output_sha256: str | None
    guardrail_action: GuardrailAction
    outcome: str


# What a run has spent so far, as budgets count it: USD over the run, model calls this agent
# type has sent in the run, and tokens of this agent invocation.
@dataclass(frozen=True, slots=True)
class Spend:
    run_usd: Decimal
    agent_calls: int
    invocation_tokens: int


class LlmCallStore(Protocol):
    async def spend(self, call: CallContext) -> Spend: ...

    async def record(self, row: LlmCall) -> None: ...
