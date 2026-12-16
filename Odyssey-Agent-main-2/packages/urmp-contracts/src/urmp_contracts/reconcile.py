from typing import Annotated, Literal, Self

from pydantic import Field, JsonValue, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.digest import sha256_hex
from urmp_contracts.envelopes import ArtifactRef
from urmp_contracts.ids import NonEmpty, RunId, Slug

# The target-state reconciler (doc 10, 9.2; ADR-056): each desired GitHub object is classified
# against what the snapshot found, by the target skill's similarity. Never write blindly: a
# conflict and a drift wait for a human, and a found object that is ours but no longer desired
# is reported, never deleted.
ReconcileClass = Literal["absent", "identical", "equivalent", "drift", "conflict", "orphan"]
Action = Literal["create", "skip", "reapply", "adopt", "report", "decide"]
DECIDED = frozenset({"drift", "conflict"})
REAPPLY, ADOPT = "reapply", "adopt"
Reason = Annotated[str, Field(min_length=1, max_length=500)]
# The GitHub target skills whose objects the desired state holds.
TEAM, REPO, RULESET, PROPERTY, ISSUE_TYPE = (
    "identity.team", "code.repo", "code.ruleset", "governance.custom-property",
    "work-tracking.issue-type",
)  # fmt: skip
COLLABORATOR, CODEOWNERS = "code.collaborator", "code.codeowners"
MANNEQUIN = "identity.mannequin"
WEBHOOK = "integrations.webhook"


# The decision a conflict or a drift asks, by its object (ADR-056); the plan names it (ADR-057).
def reconcile_decision_id(entity: str, key: str) -> str:
    return f"dec:reconcile:{sha256_hex(f'{entity}\n{key}'.encode())[:24]}"


def source_decision_id(entity: str, key: str) -> str:
    return f"dec:source:{sha256_hex(f'{entity}\n{key}'.encode())[:24]}"


# One object the migration wants in the target, shaped as the target skill's read tool returns
# it, so the two sides are compared alike.
class DesiredObject(ContractModel):
    entity: NonEmpty
    item: dict[str, JsonValue]
    sources: tuple[NonEmpty, ...] = ()
    notes: tuple[NonEmpty, ...] = ()


class ReconcileItem(ContractModel):
    entity: NonEmpty
    key: NonEmpty
    label: NonEmpty
    classification: ReconcileClass
    action: Action
    detail: NonEmpty | None = None
    sources: tuple[NonEmpty, ...] = ()
    # For a conflict or a drift: what a human may choose, the safe default, and the options that
    # need a reason.
    options: tuple[NonEmpty, ...] = ()
    default: NonEmpty | None = None
    needs_reason: tuple[NonEmpty, ...] = ()
    # The human's answer, once given.
    choice: NonEmpty | None = None
    reason: Reason | None = None
    by: NonEmpty | None = None

    @model_validator(mode="after")
    def _decided_fits(self) -> Self:
        asks = self.classification in DECIDED
        if asks != bool(self.options) or asks != (self.action == "decide"):
            raise ValueError("a conflict or a drift, and only those, asks a human with options")
        if self.default is not None and self.default not in self.options:
            raise ValueError("default must be one of the options")
        if self.choice is not None and self.choice not in self.options:
            raise ValueError("choice must be one of the options")
        return self


# projects are the run's projects in scope, as the foundation offered them as property values.
class ReconcileEntities(ContractModel):
    tenant: Slug
    run_id: RunId
    pack: NonEmpty
    snapshot: ArtifactRef | None
    projects: tuple[NonEmpty, ...] = ()


# A desired object a human chooses about before it is planned (doc 10, 12.3; ADR-070): a target
# skill's source options, for an object the target does not hold yet.
class SourceAsk(ContractModel):
    entity: NonEmpty
    key: NonEmpty
    label: NonEmpty
    question: NonEmpty
    options: Annotated[tuple[NonEmpty, ...], Field(min_length=2)]
    default: NonEmpty
    needs_reason: tuple[NonEmpty, ...] = ()
    sources: tuple[NonEmpty, ...] = ()


class ReconcileSummary(ContractModel):
    tenant: Slug
    run_id: RunId
    counts: dict[NonEmpty, Annotated[int, Field(ge=0)]]
    # The conflicts and drifts, each a decision for a human.
    asks: tuple[ReconcileItem, ...] = ()
    # The equivalents and orphans: no one needs to act, but the story names them.
    noted: tuple[ReconcileItem, ...] = ()
    notes: tuple[NonEmpty, ...] = ()
    source_asks: tuple[SourceAsk, ...] = ()


class ReconcileAnswer(ContractModel):
    entity: NonEmpty
    key: NonEmpty
    choice: NonEmpty
    by: NonEmpty
    reason: Reason | None = None


class RecordReconcile(ContractModel):
    tenant: Slug
    run_id: RunId
    answers: tuple[ReconcileAnswer, ...]
