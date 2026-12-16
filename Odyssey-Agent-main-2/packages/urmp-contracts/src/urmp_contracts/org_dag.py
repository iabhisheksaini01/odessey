from typing import Annotated, Literal

from pydantic import Field, JsonValue

from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import ArtifactRef
from urmp_contracts.human import DecisionId
from urmp_contracts.identity_map import IdentityLink
from urmp_contracts.ids import NonEmpty, OperationId, RunId, Slug

# The org DAG (doc 10, 10.1; ADR-057): one operation per action the plan takes on the target,
# each at its level L0-L11 and after the operations it needs. The plan runs level by level, in
# this order; a cycle fails the plan, never resolved automatically.
Level = Annotated[int, Field(ge=0, le=11)]
EdgeType = Literal["reference", "containment", "level", "cross_repo", "rule", "decision"]


class DagEdge(ContractModel):
    before: OperationId
    type: EdgeType
    why: NonEmpty


# One write the plan will make. target is the object's name on GitHub, after any rename a human
# chose; item is the desired object, what the dry run (10.2) sends.
class PlannedOp(ContractModel):
    operation_id: OperationId
    kind: NonEmpty
    entity: NonEmpty
    target: NonEmpty
    level: Level
    order: Annotated[int, Field(ge=0)]
    item: dict[str, JsonValue]
    after: tuple[DagEdge, ...] = ()
    decision: DecisionId | None = None
    sources: tuple[NonEmpty, ...] = ()
    # The wave it runs in, once the waves are planned (10.2; ADR-058); 0 for org-level work.
    wave: Annotated[int, Field(ge=0)] | None = None


# An operation a human's answer removed, directly or because the object it needs will not exist.
class DroppedOp(ContractModel):
    entity: NonEmpty
    target: NonEmpty
    kind: NonEmpty
    why: NonEmpty


# A human's answer to a source ask (ADR-070); objects not answered take the default.
class SourceAnswer(ContractModel):
    entity: NonEmpty
    key: NonEmpty
    choice: NonEmpty


class BuildOrgDag(ContractModel):
    tenant: Slug
    run_id: RunId
    pack: NonEmpty
    projects: tuple[NonEmpty, ...] = ()
    # The run's identity links: the pending invitations become operations.
    identities: tuple[IdentityLink, ...] = ()
    source_answers: tuple[SourceAnswer, ...] = ()
    # A human chose the objects to migrate: the ones left out are read from the run's store.
    scoped: bool = False


class OrgDagSummary(ContractModel):
    tenant: Slug
    run_id: RunId
    artifact: ArtifactRef
    levels: dict[NonEmpty, Annotated[int, Field(ge=0)]]
    dropped: tuple[DroppedOp, ...] = ()
    notes: tuple[NonEmpty, ...] = ()
