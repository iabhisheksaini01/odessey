from decimal import Decimal

import pytest
from llm_fakes import BUDGETS, PRICE
from urmp_contracts.errors import BudgetExceededError
from urmp_control.llm.budgets import call_cost, output_allowance
from urmp_control.llm.records import Spend
from urmp_control.llm.types import CallContext, Usage

pytestmark = pytest.mark.unit

CALL = CallContext(
    tenant="contoso-poc",
    run_id="run_0007",
    agent="mapping_agent",
    invocation_id="inv-1",
    prompt_version="mapping_agent@1",
)


def spend(usd: str = "0", calls: int = 0, tokens: int = 0) -> Spend:
    return Spend(run_usd=Decimal(usd), agent_calls=calls, invocation_tokens=tokens)


class TestCallCost:
    def test_each_token_kind_is_billed_at_its_own_price(self) -> None:
        usage = Usage(
            input_tokens=1_000_000,
            output_tokens=100_000,
            cache_read_tokens=500_000,
            cache_write_tokens=200_000,
        )
        # 1.00 + 10.00 * 0.1 + 0.10 * 0.5 + 1.25 * 0.2
        assert call_cost(usage, PRICE) == Decimal("2.30")

    def test_no_tokens_cost_nothing(self) -> None:
        assert call_cost(Usage(input_tokens=0, output_tokens=0), PRICE) == 0

    def test_cost_is_exact_for_small_calls(self) -> None:
        assert call_cost(Usage(input_tokens=3, output_tokens=1), PRICE) == Decimal("0.000013")


class TestOutputAllowance:
    def test_allowance_is_what_is_left_of_the_invocation_tokens(self) -> None:
        assert output_allowance(BUDGETS, spend(tokens=9_000), CALL) == 1_000

    def test_run_at_its_usd_budget_is_refused(self) -> None:
        with pytest.raises(BudgetExceededError, match=r"run_0007.*5\.00 of 5 USD"):
            output_allowance(BUDGETS, spend(usd="5.00"), CALL)

    def test_run_just_under_its_usd_budget_may_call(self) -> None:
        assert output_allowance(BUDGETS, spend(usd="4.99"), CALL) == 10_000

    def test_agent_type_at_its_call_limit_is_refused(self) -> None:
        with pytest.raises(BudgetExceededError, match=r"mapping_agent.*50 of 50 calls"):
            output_allowance(BUDGETS, spend(calls=50), CALL)

    def test_agent_override_replaces_the_default_call_limit(self) -> None:
        budgets = BUDGETS.model_copy(
            update={"per_agent_type_calls_by_agent": {"mapping_agent": 60}}
        )
        assert output_allowance(budgets, spend(calls=50), CALL) == 10_000
        with pytest.raises(BudgetExceededError, match="60 of 60 calls"):
            output_allowance(budgets, spend(calls=60), CALL)

    def test_override_for_another_agent_does_not_apply(self) -> None:
        budgets = BUDGETS.model_copy(update={"per_agent_type_calls_by_agent": {"other": 60}})
        with pytest.raises(BudgetExceededError):
            output_allowance(budgets, spend(calls=50), CALL)

    def test_invocation_with_no_tokens_left_is_refused(self) -> None:
        with pytest.raises(BudgetExceededError, match=r"inv-1.*10000 of 10000 tokens"):
            output_allowance(BUDGETS, spend(tokens=10_000), CALL)
