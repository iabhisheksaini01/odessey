from typing import Annotated, Literal, Self

from pydantic import Field, JsonValue, ValidationError, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.canonical.catalog import CATALOG
from urmp_contracts.canonical.entity import Lowering, SourceRef
from urmp_contracts.errors import InvalidIdError, describe_validation_error
from urmp_contracts.human import MAX_REASON
from urmp_contracts.ids import NonEmpty, RunId, Slug, make_entity_id
from urmp_contracts.mapping_run import UnmappedItem, UnmappedRef
from urmp_contracts.rules import RuleHit, RuleMatch, RuleRef

# The Mapping Agent's proposals (doc 10, 8.2; ADR-052): a canonical form for one unmapped item
# and how GitHub would carry it. A proposal is unverified: the canonical model judges its form,
# a human approves or rejects it, and one that is not confident enough, or only emulated, waits
# for sandbox validation (Phase 11) as a pending rule. Nothing is written into the pack's maps.
CONFIDENT = 0.85
Confidence = Annotated[float, Field(ge=0, le=1)]


class GitHubLowering(ContractModel):
    # A ruleset rule type, or another GitHub feature, as the target skill names it.
    ruleset_rule: NonEmpty
    level: Literal["enterprise", "organization", "repository"]
    # Which repositories or branches it applies to.
    target: NonEmpty


class MappingProposal(ContractModel):
    source_signature: NonEmpty
    # The canonical record's fields, without id and source.
    proposed_ir: dict[str, JsonValue] | None = None
    github_lowering: GitHubLowering | None = None
    lowering: Lowering
    caveats: tuple[NonEmpty, ...] = ()
    confidence: Confidence
    evidence: tuple[NonEmpty, ...] = ()
    reason: Annotated[str, Field(min_length=1, max_length=MAX_REASON)]

    @model_validator(mode="after")
    def _fits_its_lowering(self) -> Self:
        carried = self.lowering in (Lowering.NATIVE, Lowering.EMULATED)
        if carried and (self.proposed_ir is None or self.github_lowering is None):
            raise ValueError("a native or emulated lowering needs proposed_ir and github_lowering")
        if self.lowering is Lowering.GAP and self.github_lowering is not None:
            raise ValueError("a gap has no github_lowering")
        if self.proposed_ir is not None and not self.evidence:
            raise ValueError("a proposed form cites evidence")
        return self

    # Doc 10, 8.2 development note.
    def needs_sandbox(self) -> bool:
        return self.confidence < CONFIDENT or self.lowering is Lowering.EMULATED


# The record the proposed form would be, as the item's canonical model judges it. The id is a
# stand-in built from the item; the real one comes from the map rule a proposal becomes.
def proposal_problems(
    proposal: MappingProposal, item: UnmappedItem, *, tenant: str, provider: str
) -> list[str]:
    if proposal.source_signature != item.issue.source_signature:
        return [f"source_signature must be {item.issue.source_signature}"]
    if proposal.proposed_ir is None:
        return []
    model = CATALOG.get(item.entity)
    if model is None:
        return [f"{item.entity} is not a canonical type"]
    if proposal.proposed_ir.get("entity", item.entity) != item.entity:
        return [f"proposed_ir must be a {item.entity}"]
    try:
        entity_id = make_entity_id(
            tenant=tenant, provider=provider, scope="proposal", entity=item.entity,
            source_id=item.id,
        )  # fmt: skip
    except InvalidIdError as error:
        return [str(error)]
    data: dict[str, JsonValue] = {
        **proposal.proposed_ir,
        "entity": item.entity,
        "id": entity_id,
        "source": SourceRef(provider=provider, ref=item.id, skill=item.skill).model_dump(),
    }
    if "lowering" in model.model_fields:
        data["lowering"] = proposal.lowering.value
    try:
        model.model_validate(data)
    except ValidationError as error:
        return [f"proposed_ir is not a valid {item.entity}: {describe_validation_error(error)}"]
    return []


# What a mapping rule emits (ADR-064): the construct's own fields and its GitHub lowering. Where
# the item applies (scope, enforcement) is what the item's map rules emitted, as with map rules
# that continue, and it wins over anything the rule carries: a rule never brings another item's
# scope.
class MappingEmit(ContractModel):
    proposed_ir: dict[str, JsonValue] | None = None
    github_lowering: GitHubLowering | None = None


# The proposal a found or candidate rule makes for an item. Found: its exact signature matched
# an approved, validated rule. Candidate: a similar rule that still needs a sandbox run here.
def rule_proposal(match: RuleMatch, item: UnmappedItem) -> MappingProposal:
    hit = match.hit
    if hit is None:
        raise ValueError("a miss proposes nothing")
    emit = MappingEmit.model_validate(hit.emit)
    if match.outcome == "found":
        confidence = 1.0
        reason = (
            f"Approved rule {hit.rule} matches this signature exactly; it passed "
            f"{hit.passed_validations} sandbox validations and was approved by {hit.approved_by}."
        )
    else:
        confidence = max(0.0, hit.similarity or 0.0)
        reason = (
            f"Approved rule {hit.rule} is {confidence:.2f} similar to this item; it passed "
            f"{hit.passed_validations} sandbox validations elsewhere and needs one here."
        )
    form = None if emit.proposed_ir is None else {**emit.proposed_ir, **item.issue.emitted}
    return MappingProposal(
        source_signature=item.issue.source_signature, proposed_ir=form,
        github_lowering=emit.github_lowering, lowering=hit.lowering, confidence=confidence,
        evidence=(str(hit.rule),), reason=reason,
    )  # fmt: skip


class ProposedMapping(ContractModel):
    item: UnmappedRef
    proposal: MappingProposal
    source: Literal["agent", "fallback", "rule"]
    # Why the fallback ran, as stored agent outputs name it.
    reason: NonEmpty | None = None
    status: Literal["unverified"] = "unverified"
    # The rule library's answer (ADR-064); None for proposals made before the search existed.
    rule: RuleMatch | None = None

    @model_validator(mode="after")
    def _reason_for_a_fallback(self) -> Self:
        if (self.source == "fallback") != (self.reason is not None):
            raise ValueError("reason is set exactly for a fallback")
        return self

    @model_validator(mode="after")
    def _rule_source_has_its_rule(self) -> Self:
        by_rule = self.rule is not None and self.rule.outcome != "miss" and (
            self.rule.set_aside is None
        )  # fmt: skip
        if (self.source == "rule") != by_rule:
            raise ValueError("source is rule exactly when a found or candidate rule proposed")
        return self

    def used_rule(self) -> RuleHit | None:
        return self.rule.hit if self.source == "rule" and self.rule is not None else None


# After the human's answer: rejected, approved, or approved but waiting for the sandbox.
class DecidedMapping(ContractModel):
    proposed: ProposedMapping
    decision_id: NonEmpty
    status: Literal["rejected", "approved", "pending_rule"]

    # The approved library rule an approved mapping used as is: what the plan pins (ADR-066). A
    # candidate's mapping is never approved; it waits for its sandbox run as a pending rule.
    def pinned_rule(self) -> RuleRef | None:
        hit = self.proposed.used_rule()
        return hit.rule if self.status == "approved" and hit is not None else None

    @classmethod
    def of(cls, proposed: ProposedMapping, decision_id: str, approved: bool) -> Self:
        if not approved:
            return cls(proposed=proposed, decision_id=decision_id, status="rejected")
        # A found rule was validated and approved already; a candidate needs a run here.
        match = proposed.rule if proposed.source == "rule" else None
        if match is not None:
            waits = match.outcome == "candidate"
        else:
            waits = proposed.proposal.needs_sandbox()
        status: Literal["approved", "pending_rule"] = "pending_rule" if waits else "approved"
        return cls(proposed=proposed, decision_id=decision_id, status=status)


class FindUnmapped(ContractModel):
    tenant: Slug
    run_id: RunId
    pack: NonEmpty


class UnmappedFound(ContractModel):
    tenant: Slug
    run_id: RunId
    items: tuple[UnmappedRef, ...]


class ProposeMapping(ContractModel):
    tenant: Slug
    run_id: RunId
    pack: NonEmpty
    item: UnmappedRef
