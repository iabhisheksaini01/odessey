from collections.abc import Sequence

from pydantic import BaseModel, ValidationError
from urmp_contracts.digest import canonical_json
from urmp_contracts.errors import ConfigError, describe_validation_error
from urmp_contracts.target_snapshot import (
    TargetEvidence,
    TargetReadPlan,
    plan_problems,
    read_everything,
)

from urmp_control.agents.catalog import catalog_entry
from urmp_control.agents.template import AgentRun, AgentSpec
from urmp_control.llm.gateway import SUBMIT_TOOL
from urmp_control.llm.types import JsonObject, Message, Text, Untrusted

# The Target Supervisor (doc 10, 9.1; ADR-055): picks which target skills the snapshot reads,
# from the canonical types the run holds. It holds no tools and never sees what the reads
# return. A rule keeps every skill the desired state needs; its fallback reads every candidate.
TARGET_SUPERVISOR = "target_supervisor"
EVIDENCE_ORIGIN = "urmp:target-candidates"


def _evidence(raw: JsonObject) -> TargetEvidence:
    try:
        return TargetEvidence.model_validate(raw)
    except ValidationError as error:
        raise ConfigError(f"target supervisor task: {describe_validation_error(error)}") from None


def _task_message(raw: JsonObject) -> Message:
    evidence = _evidence(raw)
    text = (
        f"Pick which target skills the snapshot of run {evidence.run_id} reads. The candidates "
        f"follow as JSON. Then call {SUBMIT_TOOL} once."
    )
    data = canonical_json(evidence.model_dump(mode="json")).decode("utf-8")
    return Message(role="user", blocks=(Text(text), Untrusted(EVIDENCE_ORIGIN, data)))


def target_supervisor_spec(evidence: TargetEvidence) -> AgentSpec:
    def valid(result: BaseModel) -> Sequence[str]:
        if not isinstance(result, TargetReadPlan):
            return [f"expected a TargetReadPlan, got {type(result).__name__}"]
        return plan_problems(result, evidence)

    async def fallback(run: AgentRun, raw: JsonObject, reason: str) -> BaseModel:
        return read_everything(_evidence(raw))

    return AgentSpec(
        agent=TARGET_SUPERVISOR,
        model_alias=catalog_entry(TARGET_SUPERVISOR).model_alias,
        task_message=_task_message,
        fallback=fallback,
        validators=(valid,),
    )
