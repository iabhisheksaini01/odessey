from collections.abc import Mapping
from typing import Annotated, Literal, Self

from pydantic import Field, JsonValue, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.digest import sha256_hex
from urmp_contracts.ids import EntityId, NonEmpty, RunId, SkillRef, Slug
from urmp_contracts.providers import TargetProvider
from urmp_contracts.runs import Topology
from urmp_contracts.topology import TopologyDecision

# Mapping at run time (doc 10, 8.1; ADR-051). Discovery maps each source item to canonical as it
# extracts it. A map rule's `when` reads the run's facts from MappingContext; an item no rule
# maps, or one whose output is not a valid canonical record, becomes a MappingIssue in the
# mapping queue, and the skill's other records are kept.


class TopologyFacts(ContractModel):
    topology: Topology
    # Project names, as the maps see projects.
    excluded: tuple[NonEmpty, ...] = ()
    own_org: tuple[NonEmpty, ...] = ()


class TargetFacts(ContractModel):
    flavor: NonEmpty
    plan: NonEmpty | None = None
    emu: bool


# What `when` may read: context.topology, context.target and context.decisions (answered
# decisions by id, the choice as value). Saved once per run, before discovery.
class MappingContext(ContractModel):
    tenant: Slug
    run_id: RunId
    topology: TopologyFacts | None = None
    target: TargetFacts | None = None
    decisions: Mapping[NonEmpty, NonEmpty] = Field(default_factory=dict)

    @classmethod
    def of(
        cls,
        tenant: str,
        run_id: str,
        target: TargetProvider | None,
        topology: TopologyDecision | None,
        decisions: Mapping[str, str],
    ) -> "MappingContext":
        return cls(
            tenant=tenant,
            run_id=run_id,
            topology=None if topology is None else TopologyFacts(
                topology=topology.topology,
                excluded=tuple(p.name for p in topology.excluded),
                own_org=tuple(p.name for p in topology.own_org),
            ),
            target=None if target is None else TargetFacts(
                flavor=target.flavor, plan=target.plan, emu=target.emu
            ),
            decisions=dict(sorted(decisions.items())),
        )  # fmt: skip

    def values(self) -> dict[str, JsonValue]:
        dumped = self.model_dump(mode="json", exclude={"tenant", "run_id"}, exclude_none=True)
        return dict(dumped)


IssueKind = Literal["unmapped", "mapping_failed"]
ItemKey = Annotated[str, Field(pattern=r"^item_[0-9a-f]{24}$")]


# An item the maps did not turn into a record: unmapped (no rule decides it; the Mapping Agent's,
# doc 10, 8.2) or mapping_failed (a bug in the map). Never dropped: it stays in the queue with
# the source item it came from.
class MappingIssue(ContractModel):
    item_key: ItemKey
    kind: IssueKind
    source_signature: NonEmpty
    # The rule or check that failed; may quote source values, so it stays in the store.
    detail: NonEmpty | None = None
    item: dict[str, JsonValue]
    # The arguments of the call that returned the item, such as its project.
    call: dict[str, JsonValue] = Field(default_factory=dict)
    # What the rules that matched built before none ended it, such as a scope (ADR-052).
    emitted: dict[str, JsonValue] = Field(default_factory=dict)
    # Set when a map's unmapped form recorded the item: the record waits for a mapping too.
    record_id: EntityId | None = None


UnmappedId = Annotated[str, Field(pattern=r"^unm_[0-9a-f]{24}$")]


def unmapped_id(invocation_id: str, item_key: str) -> str:
    return f"unm_{sha256_hex(f'{invocation_id}\n{item_key}'.encode())[:24]}"


# What the workflow carries for a queued item: enough to name it, never its source data, which
# stays in the store (ADR-052).
class UnmappedRef(ContractModel):
    id: UnmappedId
    invocation_id: NonEmpty
    item_key: ItemKey
    skill: SkillRef
    entity: NonEmpty
    source_signature: NonEmpty


# One queued unmapped item, as the Mapping Agent gets it: the skill that read it and the
# canonical type its records have.
class UnmappedItem(ContractModel):
    id: UnmappedId
    invocation_id: NonEmpty
    skill: SkillRef
    entity: NonEmpty
    issue: MappingIssue

    @model_validator(mode="after")
    def _id_matches(self) -> Self:
        if self.issue.kind != "unmapped":
            raise ValueError("only an unmapped item goes to the Mapping Agent")
        if self.id != unmapped_id(self.invocation_id, self.issue.item_key):
            raise ValueError("id must be unmapped_id(invocation_id, item_key)")
        return self

    def ref(self) -> UnmappedRef:
        return UnmappedRef(
            id=self.id,
            invocation_id=self.invocation_id,
            item_key=self.issue.item_key,
            skill=self.skill,
            entity=self.entity,
            source_signature=self.issue.source_signature,
        )
