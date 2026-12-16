from collections.abc import Sequence

from pydantic import BaseModel, ValidationError
from urmp_contracts.digest import canonical_json
from urmp_contracts.errors import ConfigError, describe_validation_error
from urmp_contracts.modes import ModeEvidence, ModeProposal

from urmp_control.agents.catalog import catalog_entry
from urmp_control.agents.template import AgentRun, AgentSpec
from urmp_control.llm.gateway import SUBMIT_TOOL
from urmp_control.llm.types import JsonObject, Message, Text, Untrusted

# The domain supervisor (doc 10, 7.1; ADR-044): picks a mode per invocation of one domain from
# the skills' modes, the probe counts and the limits. It holds no tools. Its fallback picks
# nothing, so every invocation runs in its declared mode; the volume rule judges either way.
DOMAIN_SUPERVISOR = "domain_supervisor"
EVIDENCE_ORIGIN = "urmp:mode-evidence"


def _evidence(raw: JsonObject) -> ModeEvidence:
    try:
        return ModeEvidence.model_validate(raw)
    except ValidationError as error:
        raise ConfigError(f"domain supervisor task: {describe_validation_error(error)}") from None


def _task_message(raw: JsonObject) -> Message:
    evidence = _evidence(raw)
    text = (
        f"Pick a mode for each candidate of the {evidence.domain} domain of run "
        f"{evidence.run_id}. The candidates follow as JSON. Then call {SUBMIT_TOOL} once."
    )
    data = canonical_json(evidence.model_dump(mode="json")).decode("utf-8")
    return Message(role="user", blocks=(Text(text), Untrusted(EVIDENCE_ORIGIN, data)))


# Every candidate gets one pick, from the modes its skill supports; the limits are the rule's.
def proposal_problems(proposal: BaseModel, evidence: ModeEvidence) -> list[str]:
    if not isinstance(proposal, ModeProposal):
        return [f"expected a ModeProposal, got {type(proposal).__name__}"]
    problems: list[str] = []
    for pick in proposal.picks:
        candidate = evidence.find(pick.invocation_id)
        if candidate is None:
            problems.append(f"{pick.invocation_id} is not a candidate")
        elif pick.mode not in candidate.supported:
            problems.append(f"{pick.invocation_id}: its skill does not support {pick.mode}")
    picked = {pick.invocation_id for pick in proposal.picks}
    missing = sorted(c.invocation_id for c in evidence.candidates if c.invocation_id not in picked)
    if missing:
        problems.append(f"no pick for {', '.join(missing)}")
    return problems


def domain_supervisor_spec(evidence: ModeEvidence) -> AgentSpec:
    def valid(result: BaseModel) -> Sequence[str]:
        return proposal_problems(result, evidence)

    async def fallback(run: AgentRun, raw: JsonObject, reason: str) -> BaseModel:
        _evidence(raw)
        return ModeProposal(picks=())

    return AgentSpec(
        agent=DOMAIN_SUPERVISOR,
        model_alias=catalog_entry(DOMAIN_SUPERVISOR).model_alias,
        task_message=_task_message,
        fallback=fallback,
        validators=(valid,),
    )
