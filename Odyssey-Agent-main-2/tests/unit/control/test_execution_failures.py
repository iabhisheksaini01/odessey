from urmp_contracts.execution import StagedOp
from urmp_contracts.tool_errors import ToolErrorCode
from urmp_control.temporal.execution_workflow import failure_decision

OP = StagedOp(operation_id="op:run_abc123:7f3c2a19aa01bb02", level=5, entity="code.policy",
              tool="github.rulesets.create")  # fmt: skip


def test_a_failure_can_be_run_again_skipped_or_escalated() -> None:
    decision = failure_decision("run_abc123", OP, "PROVIDER_REJECTED: no", 1,
                                ToolErrorCode.PROVIDER_REJECTED)  # fmt: skip
    assert decision.options == ("retry", "skip", "escalate")


def test_a_manifest_mismatch_cannot_be_run_again() -> None:
    decision = failure_decision("run_abc123", OP, "MANIFEST_MISMATCH: body differs", 1,
                                ToolErrorCode.MANIFEST_MISMATCH)  # fmt: skip
    assert decision.options == ("skip", "escalate")
    assert "new plan" in decision.question


def test_a_failure_with_no_code_can_be_run_again() -> None:
    decision = failure_decision("run_abc123", OP, "the write did not finish", 1, None)
    assert "retry" in decision.options
