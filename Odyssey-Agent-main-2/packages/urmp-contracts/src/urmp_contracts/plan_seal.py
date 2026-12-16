from typing import Annotated, Literal

from pydantic import Field

from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import ArtifactRef
from urmp_contracts.human import HumanAnswer
from urmp_contracts.ids import NonEmpty, RunId, Sha256Digest, Slug
from urmp_contracts.waves import WavesSummary

# Sealing and approving the plan (doc 10, 10.4; ADR-060). The dry run's writes are sealed with
# the context they were planned under; approvers approve that hash, and the gateway runs only an
# approved manifest's operations. A re-plan is shown against the last approved plan.
Count = Annotated[int, Field(ge=0)]


# An operation is named by what it does, entity:kind:target, since ids belong to their run.
class OpChange(ContractModel):
    key: NonEmpty
    fields: tuple[NonEmpty, ...]


class PlanDiff(ContractModel):
    # The last approved plan for the same tenant, source and target; None for the first plan.
    against: Sha256Digest | None = None
    added: tuple[NonEmpty, ...] = ()
    removed: tuple[NonEmpty, ...] = ()
    changed: tuple[OpChange, ...] = ()
    unchanged: Count = 0


# The plan screen's summary (doc 10, 10.6; ADR-062): what the plan writes, and a count per
# status. ready: writes that would send; pending: emulated rules and deferred pending rules;
# kept: what stays in Azure DevOps (excluded scope); blocked: blocked writes and rules GitHub
# cannot carry; human: decisions people took.
Status = Literal["ready", "pending", "kept", "blocked", "human"]


class PlanSummary(ContractModel):
    operations: Count
    levels: tuple[Annotated[int, Field(ge=0, le=11)], ...] = ()
    waves: Count
    lanes: dict[NonEmpty, Count] = Field(default_factory=dict)
    human_decisions: Count
    checklist_blocking: Count
    status: dict[Status, Count]
    manifest_hash: Sha256Digest


class SealPlan(ContractModel):
    tenant: Slug
    run_id: RunId
    pack: NonEmpty
    dry_run: ArtifactRef
    # Every answer given in the run so far; the plan request itself is not among them.
    answers: tuple[HumanAnswer, ...] = ()
    # The plan review's digest, sealed into the plan (ADR-061).
    review_sha256: Sha256Digest | None = None
    # For the summary and the seal (ADR-062): lanes and waves, the blocking checklist items
    # answered, and the pending rules a human deferred.
    waves: WavesSummary | None = None
    checklist_blocking: Count = 0
    deferred: tuple[NonEmpty, ...] = ()
    # The library rule versions approved mappings used (ADR-066).
    library_rules: tuple[NonEmpty, ...] = ()
    # The objects a human left out are sealed with the plan (ADR-079).
    scoped: bool = False


class SealedPlan(ContractModel):
    tenant: Slug
    run_id: RunId
    # None when the dry run left nothing to write: there is nothing to approve.
    manifest_hash: Sha256Digest | None = None
    operations: Count = 0
    approvals_required: Annotated[int, Field(ge=1)] = 1
    diff: PlanDiff = Field(default_factory=PlanDiff)
    summary: PlanSummary | None = None


class RecordPlanApproval(ContractModel):
    tenant: Slug
    run_id: RunId
    manifest_hash: Sha256Digest
    approvals_required: Annotated[int, Field(ge=1)]
    answers: tuple[HumanAnswer, ...] = Field(min_length=1)


class PlanApproval(ContractModel):
    manifest_hash: Sha256Digest
    outcome: Literal["approved", "sent_back"]
    answers: tuple[HumanAnswer, ...]


# The plan request a run is waiting on: who has approved so far, and how many are needed.
class PendingPlan(ContractModel):
    manifest_hash: Sha256Digest
    approvals_required: Annotated[int, Field(ge=1)]
    approved_by: tuple[NonEmpty, ...] = ()
    # The review's high findings each approval must acknowledge (ADR-061).
    acknowledge: tuple[NonEmpty, ...] = ()
    summary: PlanSummary | None = None
