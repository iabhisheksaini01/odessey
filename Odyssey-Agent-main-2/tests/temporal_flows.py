from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from urmp_contracts.tool_errors import TOOL_ERROR_POLICIES
    from urmp_control.temporal.errors import ACTIVITY_RETRY_POLICY, tool_error_of

# A workflow that calls one gateway tool through an activity, as Phase 5 workflows will, and
# reports either the result or the code and escalation of the error that ended it. Kept in its
# own module so the workflow sandbox imports nothing from the tests.


@workflow.defn
class CallToolFlow:
    @workflow.run
    async def run(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            data = await workflow.execute_activity(
                "call_tool",
                args=[tool, arguments],
                result_type=dict,
                schedule_to_close_timeout=timedelta(minutes=2),
                retry_policy=ACTIVITY_RETRY_POLICY,
            )
        except ActivityError as failure:
            error = tool_error_of(failure)
            if error is None:
                raise
            policy = TOOL_ERROR_POLICIES[error.code]
            return {"code": error.code.value, "escalation": policy.escalation.value}
        return {"data": data}
