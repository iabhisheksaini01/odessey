from collections.abc import Sequence

from pydantic import BaseModel, ValidationError
from urmp_contracts.digest import canonical_json
from urmp_contracts.domains import OrgEvidence, OrgProposal
from urmp_contracts.errors import ConfigError, describe_validation_error

from urmp_control.agents.catalog import catalog_entry
from urmp_control.agents.template import AgentRun, AgentSpec
from urmp_control.discovery import ORG_SUPERVISOR
from urmp_control.llm.gateway import SUBMIT_TOOL
from urmp_control.llm.types import JsonObject, Message, Text, Untrusted
from urmp_control.org_plan import catalog_proposal

# The Org Supervisor (doc 10, 7.2; ADR-045): proposes the hierarchy of the planned domains and
# which domains or entities to skip, from the domain catalog's coverage and the run's project
# facts. It holds no tools; project names in the facts come from the source org, so the evidence
# reaches it as quoted data. A human approves the hierarchy and each skip. Its fallback is the
# catalog's order with no skips.
EVIDENCE_ORIGIN = "urmp:org-evidence"


def _evidence(raw: JsonObject) -> OrgEvidence:
    try:
        return OrgEvidence.model_validate(raw)
    except ValidationError as error:
        raise ConfigError(f"org supervisor task: {describe_validation_error(error)}") from None


def _task_message(raw: JsonObject) -> Message:
    evidence = _evidence(raw)
    text = (
        f"Propose the discovery hierarchy for run {evidence.run_id}. The domain catalog's "
        f"coverage and the run's project facts follow as JSON. Call {SUBMIT_TOOL} once."
    )
    data = canonical_json(evidence.model_dump(mode="json")).decode("utf-8")
    return Message(role="user", blocks=(Text(text), Untrusted(EVIDENCE_ORIGIN, data)))


def _order_problems(proposal: OrgProposal, evidence: OrgEvidence) -> list[str]:
    planned = {d.domain: d for d in evidence.planned()}
    problems = [f"{o.domain} has no skill in the pack, so it is not planned"
                for o in proposal.orders if o.domain not in planned]  # fmt: skip
    problems += [f"no order for {name}" for name in sorted(planned)
                 if proposal.order_of(name) is None]  # fmt: skip
    for name, domain in planned.items():
        mine = proposal.order_of(name)
        for needed in domain.depends_on:
            theirs = proposal.order_of(needed)
            if mine is not None and theirs is not None and theirs >= mine:
                problems.append(f"{name} depends on {needed}, so it must be ordered after it")
    return problems


# A skip drops discovery of real data, so it must name a planned domain or covered entity, and
# cite reads the run made; one the model made up would hide part of the org.
def _skip_problems(proposal: OrgProposal, evidence: OrgEvidence) -> list[str]:
    known = evidence.refs()
    problems = []
    for skip in proposal.skips:
        if skip.kind == "domain":
            found = evidence.find(skip.name)
            if found is None or not found.planned:
                problems.append(f"{skip.target} is not a planned domain")
        else:
            domain, _, entity = skip.name.partition(".")
            found = evidence.find(domain)
            if found is None or entity not in found.covered:
                problems.append(f"{skip.target} is not a covered entity")
        problems += [f"{skip.target} cites {ref}, which the evidence does not hold"
                     for ref in skip.evidence if ref not in known]  # fmt: skip
    return problems


def proposal_problems(proposal: BaseModel, evidence: OrgEvidence) -> list[str]:
    if not isinstance(proposal, OrgProposal):
        return [f"expected an OrgProposal, got {type(proposal).__name__}"]
    return _order_problems(proposal, evidence) + _skip_problems(proposal, evidence)


def org_supervisor_spec(evidence: OrgEvidence) -> AgentSpec:
    def valid(result: BaseModel) -> Sequence[str]:
        return proposal_problems(result, evidence)

    async def fallback(run: AgentRun, raw: JsonObject, reason: str) -> BaseModel:
        return catalog_proposal(_evidence(raw))

    return AgentSpec(
        agent=ORG_SUPERVISOR,
        model_alias=catalog_entry(ORG_SUPERVISOR).model_alias,
        task_message=_task_message,
        fallback=fallback,
        validators=(valid,),
    )
