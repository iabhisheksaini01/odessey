from decimal import Decimal

from urmp_contracts.errors import BudgetExceededError
from urmp_contracts.settings import Budgets, TokenPrice

from urmp_control.llm.records import Spend
from urmp_control.llm.types import CallContext, Usage

PER_MILLION = Decimal(1_000_000)


def call_cost(usage: Usage, price: TokenPrice) -> Decimal:
    return (
        usage.input_tokens * price.input
        + usage.output_tokens * price.output
        + usage.cache_read_tokens * price.cache_read
        + usage.cache_write_tokens * price.cache_write
    ) / PER_MILLION


# Checked before each call against what is already recorded, so a run can go over by at most
# the calls in flight at once; each of those is capped by the output tokens returned here.
# The run's USD ceiling holds for every model call, embeds included.
def check_run_spend(budgets: Budgets, spend: Spend, call: CallContext) -> None:
    if spend.run_usd >= budgets.per_run_usd:
        raise BudgetExceededError(
            f"run {call.run_id}: spent {spend.run_usd} of {budgets.per_run_usd} USD"
        )


def output_allowance(budgets: Budgets, spend: Spend, call: CallContext) -> int:
    check_run_spend(budgets, spend, call)
    calls = budgets.per_agent_type_calls_by_agent.get(call.agent, budgets.per_agent_type_calls)
    if spend.agent_calls >= calls:
        raise BudgetExceededError(
            f"run {call.run_id}: agent {call.agent} made {spend.agent_calls} of {calls} calls"
        )
    left = budgets.per_agent_call_tokens - spend.invocation_tokens
    if left <= 0:
        raise BudgetExceededError(
            f"invocation {call.invocation_id}: used {spend.invocation_tokens} of "
            f"{budgets.per_agent_call_tokens} tokens"
        )
    return left
