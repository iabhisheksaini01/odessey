from collections import Counter
from typing import Annotated, ClassVar, Literal, Self

from pydantic import Field, JsonValue, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import ArtifactRef
from urmp_contracts.ids import NonEmpty, RunId, Sha256Digest, SkillRef, Slug, ToolName

# The target snapshot (doc 10, 9.1; ADR-055): what already exists in the target organization,
# read before anything is written. The Target Supervisor picks which target skills to read from
# the canonical types the run has; a rule keeps every skill the desired state needs; the reads
# run through the gateway, and the model never sees what they return.
Reason = Annotated[str, Field(min_length=1, max_length=300)]
Count = Annotated[int, Field(ge=0)]


# One target skill that could be read: the canonical types it carries and how many records of
# each the run holds. required is true when any count is above zero.
class TargetCandidate(ContractModel):
    skill: SkillRef
    entity: NonEmpty
    tool: ToolName
    carries: Annotated[tuple[NonEmpty, ...], Field(min_length=1)]
    desired: dict[NonEmpty, Count]
    required: bool

    @model_validator(mode="after")
    def _required_fits(self) -> Self:
        if self.required != any(self.desired.values()):
            raise ValueError("required is true exactly when the run has records of a carried type")
        return self


class TargetEvidence(ContractModel):
    tenant: Slug
    run_id: RunId
    candidates: tuple[TargetCandidate, ...]


class TargetPick(ContractModel):
    skill: SkillRef
    read: bool
    reason: Reason


# The Target Supervisor's answer: read or skip each candidate, with why.
class TargetReadPlan(ContractModel):
    schema_version: ClassVar[str] = "1.0.0"
    picks: tuple[TargetPick, ...]
    summary: Reason | None = None


def plan_problems(plan: TargetReadPlan, evidence: TargetEvidence) -> list[str]:
    known = {c.skill: c for c in evidence.candidates}
    problems = [f"{p.skill} is not a candidate" for p in plan.picks if p.skill not in known]
    twice = sorted(skill for skill, n in Counter(p.skill for p in plan.picks).items() if n > 1)
    problems += [f"{skill} is picked more than once" for skill in twice]
    picked = {p.skill for p in plan.picks}
    problems += [f"no pick for {skill}" for skill in sorted(set(known) - picked)]
    problems += [
        f"{p.skill} carries types the run has records of; it must be read"
        for p in plan.picks
        if not p.read and p.skill in known and known[p.skill].required
    ]
    return problems


# Without the agent, every candidate is read.
def read_everything(evidence: TargetEvidence) -> TargetReadPlan:
    return TargetReadPlan(
        picks=tuple(
            TargetPick(skill=c.skill, read=True, reason="the fallback reads every candidate")
            for c in evidence.candidates
        )
    )


# One object of the snapshot, as a line of the artifact. key is the skill's identity fields;
# a second object with the same key gets "#2", and so on.
class SnapshotEntry(ContractModel):
    skill: SkillRef
    entity: NonEmpty
    key: NonEmpty
    fingerprint: Sha256Digest
    item: dict[str, JsonValue]


class TargetFingerprint(ContractModel):
    entity: NonEmpty
    key: NonEmpty
    fingerprint: Sha256Digest
    line: Count


class PlanTargetReads(ContractModel):
    tenant: Slug
    run_id: RunId
    pack: NonEmpty


class PlannedTargetReads(ContractModel):
    evidence: TargetEvidence
    plan: TargetReadPlan
    source: Literal["agent", "fallback"]
    reason: NonEmpty | None = None


class SnapshotTarget(ContractModel):
    tenant: Slug
    run_id: RunId
    pack: NonEmpty
    plan: TargetReadPlan


class TargetSnapshot(ContractModel):
    tenant: Slug
    run_id: RunId
    artifact: ArtifactRef | None
    counts: dict[NonEmpty, Count]
    skipped: tuple[TargetPick, ...] = ()
