import json
from collections.abc import Callable, Sequence

from pydantic import BaseModel, ValidationError
from urmp_contracts.canonical.catalog import CATALOG
from urmp_contracts.canonical.entity import Lowering
from urmp_contracts.digest import canonical_json
from urmp_contracts.errors import ConfigError, describe_validation_error
from urmp_contracts.mapping_proposals import MappingProposal, proposal_problems
from urmp_contracts.mapping_run import UnmappedItem
from urmp_contracts.rules import RuleHit

from urmp_control.agents.catalog import catalog_entry
from urmp_control.agents.template import AgentRun, AgentSpec
from urmp_control.llm.gateway import SUBMIT_TOOL
from urmp_control.llm.types import JsonObject, Message, Text, Untrusted

# The Mapping Agent (doc 10, 8.2; ADR-052): proposes a canonical form and a GitHub lowering for
# one item no map rule decides. It reads the target skills of the item's domain as knowledge
# and holds no tools. The source item reaches it as quoted data; the canonical schema is ours.
# The canonical model judges its form, a human decides, and a proposal never changes a map. Its
# fallback is a gap with no form, which leaves the item to the human.
MAPPING_AGENT = "mapping_agent"
ITEM_ORIGIN = "urmp:unmapped-item"
EXAMPLES_ORIGIN = "urmp:rule-examples"


def _item(raw: JsonObject) -> UnmappedItem:
    try:
        return UnmappedItem.model_validate(raw)
    except ValidationError as error:
        raise ConfigError(f"mapping task: {describe_validation_error(error)}") from None


def _task_message(raw: JsonObject, examples: Sequence[RuleHit] = ()) -> Message:
    item = _item(raw)
    model = CATALOG.get(item.entity)
    if model is None:
        raise ConfigError(f"{item.entity} is not a canonical type")
    schema = json.dumps(model.model_json_schema(), sort_keys=True)
    text = (
        f"No map rule of skill {item.skill} decides item {item.id} "
        f"(signature {item.issue.source_signature}). Propose its canonical {item.entity} and how "
        f"GitHub carries it, then call {SUBMIT_TOOL} once. proposed_ir holds the {item.entity} "
        "fields without id and source; 'emitted' below is what the rules that matched already "
        f"built. The {item.entity} JSON schema: {schema}"
    )
    issue = item.issue
    data = {"item": issue.item, "call": issue.call, "emitted": issue.emitted}
    quoted = canonical_json(data).decode("utf-8")
    blocks: list[Text | Untrusted] = [Text(text), Untrusted(ITEM_ORIGIN, quoted)]
    # Similar approved rules (ADR-064). They were learned from other items' source data, so they
    # are quoted too; without examples the message is as before.
    if examples:
        shown = canonical_json([hit.for_model() for hit in examples]).decode("utf-8")
        blocks += [
            Text(
                "Approved rules for similar items, from the rule library, with their cosine "
                "similarity to this one. They are examples, not answers: propose for this "
                "item's own settings."
            ),
            Untrusted(EXAMPLES_ORIGIN, shown),
        ]
    return Message(role="user", blocks=tuple(blocks))


# lowers checks the proposal against the GitHub lowering: a form that does not give the ruleset
# rule it claims is sent back with the maps' reason (ADR-065).
def mapping_agent_spec(
    item: UnmappedItem,
    *,
    tenant: str,
    provider: str,
    examples: Sequence[RuleHit] = (),
    lowers: Callable[[MappingProposal], str | None] | None = None,
) -> AgentSpec:
    def proposal_valid(result: BaseModel) -> Sequence[str]:
        if not isinstance(result, MappingProposal):
            return [f"expected a MappingProposal, got {type(result).__name__}"]
        problems = proposal_problems(result, item, tenant=tenant, provider=provider)
        if problems or lowers is None:
            return problems
        problem = lowers(result)
        return [problem] if problem else []

    async def fallback(run: AgentRun, raw: JsonObject, reason: str) -> BaseModel:
        _item(raw)
        why = f"The Mapping Agent did not finish ({reason}); a human decides."
        return MappingProposal(
            source_signature=item.issue.source_signature,
            lowering=Lowering.GAP,
            confidence=0,
            reason=why[:500],
        )

    return AgentSpec(
        agent=MAPPING_AGENT,
        model_alias=catalog_entry(MAPPING_AGENT).model_alias,
        task_message=lambda raw: _task_message(raw, examples),
        fallback=fallback,
        validators=(proposal_valid,),
    )
