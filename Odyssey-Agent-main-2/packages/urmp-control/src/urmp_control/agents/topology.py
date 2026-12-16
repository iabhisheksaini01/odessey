from collections.abc import Sequence

from pydantic import BaseModel, ValidationError
from urmp_contracts.digest import canonical_json
from urmp_contracts.errors import ConfigError, describe_validation_error
from urmp_contracts.topology import TopologyEvidence, TopologyProposal

from urmp_control.agents.catalog import catalog_entry
from urmp_control.agents.template import AgentRun, AgentSpec
from urmp_control.engines.topology import fallback_proposal
from urmp_control.llm.gateway import SUBMIT_TOOL
from urmp_control.llm.types import JsonObject, Message, Text, Untrusted

# The Topology Agent (doc 10, 4.3 and 6.2; ADR-041): recommends A, B or C from the evidence
# summary. It holds no tools; the evidence reaches it as quoted data, since project, group and
# pipeline names come from the source org. Its fallback is option A with empty projects
# suggested for exclusion.
TOPOLOGY_AGENT = "topology_agent"
EVIDENCE_ORIGIN = "ado:topology-evidence"


def _evidence(raw: JsonObject) -> TopologyEvidence:
    try:
        return TopologyEvidence.model_validate(raw)
    except ValidationError as error:
        raise ConfigError(f"topology task: {describe_validation_error(error)}") from None


def _task_message(raw: JsonObject) -> Message:
    evidence = _evidence(raw)
    text = (
        f"Recommend a topology for the organization of run {evidence.run_id}. The evidence "
        f"follows as JSON. Cite its ledger refs, then call {SUBMIT_TOOL} once."
    )
    data = canonical_json(evidence.model_dump(mode="json")).decode("utf-8")
    return Message(role="user", blocks=(Text(text), Untrusted(EVIDENCE_ORIGIN, data)))


# The model copies refs and project names from the evidence; one it made up would send a human
# to check a read that never happened, or exclude a project that does not exist.
def proposal_problems(proposal: BaseModel, evidence: TopologyEvidence) -> list[str]:
    if not isinstance(proposal, TopologyProposal):
        return [f"expected a TopologyProposal, got {type(proposal).__name__}"]
    known = evidence.refs()
    problems = [f"evidence cites {ref}, which the evidence does not hold"
                for ref in proposal.evidence if ref not in known]  # fmt: skip
    for exception in proposal.exceptions:
        if evidence.find(exception.project) is None:
            problems.append(
                f"exception names {exception.project}, which the evidence does not list"
            )
        if exception.suggest == "own_org" and proposal.recommended != "C":
            problems.append(f"{exception.project}: own_org goes only with a C recommendation")
    return problems


def topology_agent_spec(evidence: TopologyEvidence) -> AgentSpec:
    def valid(result: BaseModel) -> Sequence[str]:
        return proposal_problems(result, evidence)

    async def fallback(run: AgentRun, raw: JsonObject, reason: str) -> BaseModel:
        return fallback_proposal(_evidence(raw), reason)

    return AgentSpec(
        agent=TOPOLOGY_AGENT,
        model_alias=catalog_entry(TOPOLOGY_AGENT).model_alias,
        task_message=_task_message,
        fallback=fallback,
        validators=(valid,),
    )
