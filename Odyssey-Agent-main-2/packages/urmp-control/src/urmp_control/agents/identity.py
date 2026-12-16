from collections.abc import Sequence

from pydantic import BaseModel, ValidationError
from urmp_contracts.digest import canonical_json
from urmp_contracts.errors import ConfigError, describe_validation_error
from urmp_contracts.identity_map import IdentityFacts, IdentityProposal

from urmp_control.agents.catalog import catalog_entry
from urmp_control.agents.template import AgentRun, AgentSpec
from urmp_control.llm.gateway import SUBMIT_TOOL
from urmp_control.llm.types import JsonObject, Message, Text, Untrusted

# The Identity Agent (doc 10, 8.3; ADR-053): proposes one fate for an identity the rules flagged
# as ambiguous (a login two identities claim, a shared mailbox, a service-like account). It
# holds no tools and sees the minimum: the address split, never whole. A human decides; its
# fallback proposes nothing, which leaves the identity to the human.
IDENTITY_AGENT = "identity_agent"
FACTS_ORIGIN = "urmp:identity-facts"


def _facts(raw: JsonObject) -> IdentityFacts:
    try:
        return IdentityFacts.model_validate(raw)
    except ValidationError as error:
        raise ConfigError(f"identity task: {describe_validation_error(error)}") from None


def _task_message(raw: JsonObject) -> Message:
    facts = _facts(raw)
    text = (
        f"Identity {facts.identity_id} is ambiguous ({', '.join(facts.reasons)}). Propose its "
        f"fate on the GitHub target: link it to one of the candidate logins, invite it, or "
        f"exclude it. Call {SUBMIT_TOOL} once. Its facts follow as JSON."
    )
    data = canonical_json(facts.model_dump(mode="json")).decode("utf-8")
    return Message(role="user", blocks=(Text(text), Untrusted(FACTS_ORIGIN, data)))


def proposal_problems(proposal: BaseModel, facts: IdentityFacts) -> list[str]:
    if not isinstance(proposal, IdentityProposal):
        return [f"expected an IdentityProposal, got {type(proposal).__name__}"]
    login = proposal.github_login
    if login is not None and login.lower() not in {c.lower() for c in facts.candidate_logins}:
        return [f"{login} is not a candidate login; link only to one the facts name"]
    return []


def identity_agent_spec(facts: IdentityFacts) -> AgentSpec:
    def proposal_valid(result: BaseModel) -> Sequence[str]:
        return proposal_problems(result, facts)

    async def fallback(run: AgentRun, raw: JsonObject, reason: str) -> BaseModel:
        _facts(raw)
        why = f"The Identity Agent did not finish ({reason}); a human decides."
        return IdentityProposal(decision="exclude", confidence=0, reason=why[:500])

    return AgentSpec(
        agent=IDENTITY_AGENT,
        model_alias=catalog_entry(IDENTITY_AGENT).model_alias,
        task_message=_task_message,
        fallback=fallback,
        validators=(proposal_valid,),
    )
