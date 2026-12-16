from collections.abc import Sequence

from pydantic import BaseModel, ValidationError
from urmp_contracts.digest import canonical_json
from urmp_contracts.errors import ConfigError, describe_validation_error
from urmp_contracts.plan_review import PlanEvidence, PlanReview

from urmp_control.agents.catalog import catalog_entry
from urmp_control.agents.template import AgentRun, AgentSpec
from urmp_control.engines.review import review_problems
from urmp_control.llm.gateway import SUBMIT_TOOL
from urmp_control.llm.types import JsonObject, Message, Text, Untrusted

# The Plan Reviewer (doc 10, 10.5; ADR-061): reads the plan's evidence pack and adds findings an
# approver should see, each citing evidence items. It holds no tools, cannot drop or soften the
# rules' findings, and never changes the plan. Its fallback adds nothing.
PLAN_REVIEWER = "plan_reviewer"
EVIDENCE_ORIGIN = "urmp:plan-evidence"
NOTHING_ADDED = "no findings beyond the rules'"


def _evidence(raw: JsonObject) -> PlanEvidence:
    try:
        return PlanEvidence.model_validate(raw)
    except ValidationError as error:
        raise ConfigError(f"plan reviewer task: {describe_validation_error(error)}") from None


def _task_message(raw: JsonObject) -> Message:
    evidence = _evidence(raw)
    text = (
        f"Review the plan of run {evidence.run_id} before a human approves it. The evidence "
        f"follows as JSON; the rules have already turned it into findings. Then call "
        f"{SUBMIT_TOOL} once."
    )
    data = canonical_json(evidence.for_model().model_dump(mode="json")).decode("utf-8")
    return Message(role="user", blocks=(Text(text), Untrusted(EVIDENCE_ORIGIN, data)))


def plan_reviewer_spec(evidence: PlanEvidence) -> AgentSpec:
    def valid(result: BaseModel) -> Sequence[str]:
        if not isinstance(result, PlanReview):
            return [f"expected a PlanReview, got {type(result).__name__}"]
        return review_problems(result, evidence)

    async def fallback(run: AgentRun, raw: JsonObject, reason: str) -> BaseModel:
        return PlanReview(summary=NOTHING_ADDED)

    return AgentSpec(
        agent=PLAN_REVIEWER,
        model_alias=catalog_entry(PLAN_REVIEWER).model_alias,
        task_message=_task_message,
        fallback=fallback,
        validators=(valid,),
    )
