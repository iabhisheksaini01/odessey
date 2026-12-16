from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import Annotated, Literal, Self

from pydantic import Field, JsonValue, model_validator

from urmp_contracts.access_run import AccessSummary
from urmp_contracts.base import ContractModel
from urmp_contracts.bulk import SnapshotDecision, SnapshotGrant
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.checklist import ChecklistItem, PlannedQuestion, asked_item, unreadable_item
from urmp_contracts.digest import canonical_json, sha256_digest, sha256_hex
from urmp_contracts.dry_run import DryRunSummary
from urmp_contracts.envelopes import ChatAlias
from urmp_contracts.foundation import FoundationResult
from urmp_contracts.human import DecisionId, HumanAnswer, Principal, RoleGrants
from urmp_contracts.identity_map import IdentityLink
from urmp_contracts.ids import NonEmpty, PromptVersion, RunId, Sha256Digest, SkillRef, Slug
from urmp_contracts.mapping_proposals import DecidedMapping
from urmp_contracts.org_dag import OrgDagSummary
from urmp_contracts.plan_review import PlanReviewResult
from urmp_contracts.plan_seal import PlanApproval, SealedPlan
from urmp_contracts.providers import ConstraintId, ProviderResolution
from urmp_contracts.reconcile import ReconcileSummary
from urmp_contracts.skills import LocalName
from urmp_contracts.target_snapshot import TargetSnapshot
from urmp_contracts.tool_errors import Escalation, escalation_of
from urmp_contracts.topology import TopologyDecision
from urmp_contracts.unknowns import InvestigatedUnknown
from urmp_contracts.waves import WavesSummary

# What the discovery workflows pass between them (doc 10, 5.1 and 7; ADR-035). Every payload is
# small: activities persist records and return references and counts, never inventories.

Scope = dict[LocalName, NonEmpty]
# The scope key the topology decision gives each project it keeps (ADR-041).
PROJECT_SCOPE = "project"
ExtractionMode = Literal["agentic", "deterministic", "bulk"]
PlanSource = Literal["agent", "fallback"]
# derived: an engine made them from other records (ADR-054).
SetSource = Literal["agent", "fallback", "extractor", "bulk", "derived"]
# Who picked an invocation's mode (ADR-044): the domain supervisor, the volume rule that
# overrode it, or the skill's declared mode when there was no proposal.
ModeSource = Literal["agent", "rule", "declared"]
InvocationId = Annotated[str, Field(pattern=r"^inv_[0-9a-f]{24}$")]
MAX_FAILURE_MESSAGE = 1000


def _repeated(values: Sequence[object]) -> list[str]:
    return sorted(str(value) for value, n in Counter(values).items() if n > 1)


def _scope_key(scope: Mapping[str, str]) -> str:
    return canonical_json(dict(scope)).decode("utf-8")


# Stable across retries and replays, so an agent's checkpoint thread and its stored records are
# found again for the same skill and scope.
def invocation_id(skill: str, scope: Mapping[str, str]) -> str:
    digest = sha256_hex(canonical_json({"skill": skill, "scope": dict(scope)}))
    return f"inv_{digest[:24]}"


def record_hash(record: JsonValue) -> str:
    return sha256_digest(canonical_json(record))


def entity_set_digest(record_hashes: Iterable[str]) -> str:
    return sha256_digest(canonical_json(sorted(record_hashes)))


class ActivityTimeouts(ContractModel):
    attempt_seconds: Annotated[int, Field(gt=0)]
    total_seconds: Annotated[int, Field(gt=0)]

    @model_validator(mode="after")
    def _total_holds_one_attempt(self) -> Self:
        if self.total_seconds < self.attempt_seconds:
            raise ValueError("total_seconds must not be below attempt_seconds")
        return self


# Runs started on the topology step (doc 10, 6.2; ADR-041) carry no scopes: the topology decision
# gives them every project the org lists, less those excluded. Only runs started before that step
# carry their scopes in. Who started the run,
# the roles and the reminder interval are fixed at start, so update validators check them
# without reading configuration (5.3; ADR-037). accepted_constraints are hard stops the
# profile accepts for every run, such as the POC's residency mismatch (6.1; ADR-040).
class RunInput(ContractModel):
    tenant: Slug
    run_id: RunId
    scopes: tuple[Scope, ...] = ()
    timeouts: ActivityTimeouts
    started_by: Principal
    roles: RoleGrants
    reminder_seconds: Annotated[int, Field(gt=0)]
    accepted_constraints: tuple[ConstraintId, ...] = ()
    # From plan.scope_selection, fixed at start (ADR-079).
    scope_selection: bool = False

    @model_validator(mode="after")
    def _scopes_are_unique(self) -> Self:
        repeated = _repeated([_scope_key(scope) for scope in self.scopes])
        if repeated:
            raise ValueError(f"scopes listed more than once: {', '.join(repeated)}")
        return self

    @model_validator(mode="after")
    def _accepted_once(self) -> Self:
        repeated = _repeated(list(self.accepted_constraints))
        if repeated:
            raise ValueError(f"accepted constraints listed more than once: {', '.join(repeated)}")
        return self


class _Planned(ContractModel):
    source: PlanSource
    reason: NonEmpty | None = None

    @model_validator(mode="after")
    def _reason_for_a_fallback(self) -> Self:
        if (self.source == "fallback") != (self.reason is not None):
            raise ValueError("a reason is given exactly when the plan is a fallback")
        return self


class DomainTask(ContractModel):
    domain: Domain
    order: Annotated[int, Field(gt=0)]
    skills: Annotated[tuple[SkillRef, ...], Field(min_length=1)]
    # The catalog's entities the skills cover, the domains this one runs after, and why it has
    # its order (ADR-045).
    entities: tuple[NonEmpty, ...] = ()
    depends_on: tuple[Domain, ...] = ()
    reason: NonEmpty | None = None


SkipKind = Literal["domain", "entity", "project"]


# A domain, entity or project the plan leaves out, and why: no skill in the pack yet, excluded
# by the topology decision, or skipped by a human on the Org Supervisor's proposal (ADR-045).
# An entity skip names the skill it drops.
class PlanSkip(ContractModel):
    kind: SkipKind
    target: NonEmpty
    reason: NonEmpty
    skill: SkillRef | None = None
    evidence: tuple[NonEmpty, ...] = ()
    decision_id: DecisionId | None = None


# The Org Supervisor's output (doc 10, 7.2): domains to discover, in orders run one after
# another; the domains of one order run in parallel. Since 7.2 (ADR-045) the plan also carries
# the catalog's order of each domain, the skips the agent proposed, which wait for a human, and
# what is left out with its reason. Plans stored before 7.2 have none of these.
class DomainPlan(_Planned):
    pack: NonEmpty
    domains: tuple[DomainTask, ...]
    catalog_order: dict[Domain, Annotated[int, Field(gt=0)]] = Field(default_factory=dict)
    proposed: tuple[PlanSkip, ...] = ()
    skipped: tuple[PlanSkip, ...] = ()
    # The Org Supervisor's account of the plan, or the fallback's.
    summary: NonEmpty | None = None

    @model_validator(mode="after")
    def _domains_are_unique(self) -> Self:
        repeated = _repeated([task.domain for task in self.domains])
        if repeated:
            raise ValueError(f"domains listed more than once: {', '.join(repeated)}")
        repeated = _repeated([skip.target for skip in self.proposed])
        if repeated:
            raise ValueError(f"skips proposed more than once: {', '.join(repeated)}")
        return self

    @model_validator(mode="after")
    def _dependencies_run_first(self) -> Self:
        orders = {task.domain: task.order for task in self.domains}
        for task in self.domains:
            for needed in task.depends_on:
                if needed in orders and orders[needed] >= task.order:
                    raise ValueError(f"{task.domain} must run after {needed}, which it depends on")
        return self

    def orders(self) -> tuple[tuple[DomainTask, ...], ...]:
        levels = sorted({task.order for task in self.domains})
        return tuple(tuple(t for t in self.domains if t.order == level) for level in levels)

    # The human's answers: the catalog's hierarchy or the proposed one, and the proposals to
    # skip, each with the decision that skipped it. A proposal not skipped is kept and runs.
    def decide(self, *, use_catalog: bool, skips: Mapping[str, str]) -> Self:
        chosen = [p for p in self.proposed if p.target in skips]
        domains = {p.target for p in chosen if p.kind == "domain"}
        skills = {p.skill for p in chosen if p.kind == "entity"}
        tasks = []
        for task in self.domains:
            kept = tuple(ref for ref in task.skills if ref not in skills)
            if task.domain in domains or not kept:
                continue
            order = self.catalog_order.get(task.domain, task.order) if use_catalog else task.order
            tasks.append(task.model_copy(update={"order": order, "skills": kept}))
        settled = tuple(
            p.model_copy(
                update={
                    "decision_id": skips[p.target],
                    "reason": f"skipped by {skips[p.target]}: {p.reason}",
                }
            )
            for p in chosen
        )
        return self.model_copy(
            update={"domains": tuple(tasks), "proposed": (), "skipped": (*self.skipped, *settled)}
        )


# The org plan as a human decided it, recorded for the control surface (ADR-045).
class DecidedDomainPlan(ContractModel):
    tenant: Slug
    run_id: RunId
    plan: DomainPlan


# An invocation a human excluded from the run by a decision (5.3; ADR-037).
class Exclusion(ContractModel):
    invocation_id: InvocationId
    decision_id: DecisionId


class DiscoverDomainInput(ContractModel):
    run: RunInput
    pack: NonEmpty
    task: DomainTask
    excluded: tuple[Exclusion, ...] = ()
    snapshot: SnapshotDecision | None = None


# pack is the skill pack the run was planned on; a worker with another pack refuses it.
class EntityInvocation(ContractModel):
    tenant: Slug
    run_id: RunId
    pack: NonEmpty
    skill: SkillRef
    mode: ExtractionMode
    scope: Scope
    invocation_id: InvocationId
    # The probe's count for this scope, when the skill has one and the probe answered.
    volume: Annotated[int, Field(ge=0)] | None = None
    mode_source: ModeSource = "declared"
    mode_reason: NonEmpty | None = None
    snapshot: SnapshotGrant | None = None

    @model_validator(mode="after")
    def _id_matches(self) -> Self:
        if self.invocation_id != invocation_id(self.skill, self.scope):
            raise ValueError("invocation_id must be invocation_id(skill, scope)")
        if self.snapshot is not None and self.mode != "bulk":
            raise ValueError("only a bulk invocation carries a snapshot grant")
        return self


class SkippedSkill(ContractModel):
    skill: SkillRef
    reason: NonEmpty


# A domain supervisor's output (doc 10, 7.1): which skills run, in which mode, in which scopes.
class EntityExtractionPlan(_Planned):
    domain: Domain
    invocations: tuple[EntityInvocation, ...]
    skipped: tuple[SkippedSkill, ...] = ()
    # Every checklist question of the domain's skills (ADR-049).
    questions: tuple[PlannedQuestion, ...] = ()

    @model_validator(mode="after")
    def _invocations_fit(self) -> Self:
        repeated = _repeated([i.invocation_id for i in self.invocations])
        if repeated:
            raise ValueError(f"invocations listed more than once: {', '.join(repeated)}")
        asked = _repeated([f"{q.skill} {q.question.key}" for q in self.questions])
        if asked:
            raise ValueError(f"questions listed more than once: {', '.join(asked)}")
        if len({(i.tenant, i.run_id) for i in self.invocations}) > 1:
            raise ValueError("invocations must belong to one run")
        return self

    def without(self, excluded: Sequence[Exclusion]) -> Self:
        decided = {e.invocation_id: e.decision_id for e in excluded}
        dropped = [i for i in self.invocations if i.invocation_id in decided]
        skipped = tuple(
            SkippedSkill(
                skill=i.skill, reason=f"{i.invocation_id} excluded by {decided[i.invocation_id]}"
            )
            for i in dropped
        )
        return self.model_copy(
            update={
                "invocations": tuple(i for i in self.invocations if i not in dropped),
                "skipped": (*self.skipped, *skipped),
            }
        )

    # Bulk invocations run under the run's snapshot decision (ADR-044): approved, each takes
    # its grant; skipped, or with no grant, it is reported as skipped.
    def with_snapshot(self, decision: SnapshotDecision | None) -> Self:
        kept: list[EntityInvocation] = []
        skipped = list(self.skipped)
        for i in self.invocations:
            grant = decision.grants.get(i.invocation_id) if decision is not None else None
            if i.mode != "bulk":
                kept.append(i)
            elif grant is not None:
                kept.append(i.model_copy(update={"snapshot": grant}))
            else:
                why = (
                    f"skipped by {decision.decision_id}" if decision else "has no snapshot decision"
                )
                skipped.append(SkippedSkill(skill=i.skill, reason=f"{i.invocation_id} bulk {why}"))
        return self.model_copy(update={"invocations": tuple(kept), "skipped": tuple(skipped)})

    def bulk(self) -> tuple[EntityInvocation, ...]:
        return tuple(i for i in self.invocations if i.mode == "bulk")


# The bulk invocations of every domain's plan, for the run's one snapshot manifest (ADR-044).
class SnapshotRequest(ContractModel):
    tenant: Slug
    run_id: RunId
    pack: NonEmpty
    invocations: Annotated[tuple[EntityInvocation, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _bulk_of_this_run(self) -> Self:
        if any(i.mode != "bulk" for i in self.invocations):
            raise ValueError("a snapshot request lists bulk invocations only")
        if any((i.tenant, i.run_id, i.pack) != (self.tenant, self.run_id, self.pack)
               for i in self.invocations):  # fmt: skip
            raise ValueError("every invocation belongs to the request's run and pack")
        return self


# The records of one invocation, stored in control.entities; this is all the workflow sees.
class EntitySetRef(ContractModel):
    tenant: Slug
    run_id: RunId
    invocation_id: InvocationId
    skill: SkillRef
    entity: NonEmpty
    count: Annotated[int, Field(ge=0)]
    digest: Sha256Digest
    source: SetSource
    fallback_reason: NonEmpty | None = None
    prompt_version: PromptVersion | None = None
    model_alias: ChatAlias | None = None
    # Items the maps did not record, each in the mapping queue (doc 10, 8.1; ADR-051).
    unmapped: Annotated[int, Field(ge=0)] = 0
    mapping_failed: Annotated[int, Field(ge=0)] = 0

    @model_validator(mode="after")
    def _source_fits(self) -> Self:
        by_agent = self.source not in ("extractor", "bulk", "derived")
        if by_agent != (self.prompt_version is not None and self.model_alias is not None):
            raise ValueError("prompt_version and model_alias are set exactly for an agent run")
        if (self.source == "fallback") != (self.fallback_reason is not None):
            raise ValueError("fallback_reason is set exactly for a fallback")
        return self


class EntityFailure(ContractModel):
    invocation_id: InvocationId
    skill: SkillRef
    code: NonEmpty
    message: Annotated[str, Field(min_length=1, max_length=MAX_FAILURE_MESSAGE)]
    escalation: Escalation

    # Doc 10, 5.2: what the run does with the failure follows from its code alone (ADR-036).
    @model_validator(mode="after")
    def _escalation_follows_the_code(self) -> Self:
        if self.escalation != escalation_of(self.code):
            raise ValueError(f"escalation of {self.code} is {escalation_of(self.code)}")
        return self

    @classmethod
    def of(cls, invocation: EntityInvocation, code: str, message: str) -> Self:
        return cls(
            invocation_id=invocation.invocation_id,
            skill=invocation.skill,
            code=code,
            message=message[:MAX_FAILURE_MESSAGE] or code,
            escalation=escalation_of(code),
        )


# The domain's always questions, then an item for each read whose failure escalates to the
# checklist (UNREADABLE), with its skill's own question when it declares one.
def _checklist(
    plan: EntityExtractionPlan, failures: Sequence[EntityFailure]
) -> tuple[ChecklistItem, ...]:
    items = [asked_item(q.skill, q.question) for q in plan.questions if q.question.when == "always"]
    own = {q.skill: q.question for q in plan.questions if q.question.when == "unreadable"}
    items += [
        unreadable_item(f.skill, f.invocation_id, f.message, own.get(f.skill))
        for f in failures
        if f.escalation is Escalation.CHECKLIST
    ]
    return tuple(items)


class DomainResult(ContractModel):
    domain: Domain
    plan_source: PlanSource
    plan_reason: NonEmpty | None
    sets: Annotated[int, Field(ge=0)]
    records: Annotated[int, Field(ge=0)]
    by_source: dict[SetSource, Annotated[int, Field(gt=0)]]
    failures: tuple[EntityFailure, ...]
    skipped: tuple[SkippedSkill, ...]
    checklist: tuple[ChecklistItem, ...] = ()
    # Items the maps did not record, in the mapping queue (ADR-051).
    unmapped: Annotated[int, Field(ge=0)] = 0
    mapping_failed: Annotated[int, Field(ge=0)] = 0

    @classmethod
    def collect(
        cls,
        plan: EntityExtractionPlan,
        refs: Sequence[EntitySetRef],
        failures: Sequence[EntityFailure],
    ) -> Self:
        return cls(
            checklist=_checklist(plan, failures),
            unmapped=sum(ref.unmapped for ref in refs),
            mapping_failed=sum(ref.mapping_failed for ref in refs),
            domain=plan.domain,
            plan_source=plan.source,
            plan_reason=plan.reason,
            sets=len(refs),
            records=sum(ref.count for ref in refs),
            by_source=dict(sorted(Counter(ref.source for ref in refs).items())),
            failures=tuple(failures),
            skipped=plan.skipped,
        )


# A run stopped before its plan (6.1: a hard stop answered "stop", or an abort while one
# waited) has no pack, plan or domains. providers is unset only for runs started before
# provider resolution existed (ADR-040), and topology for runs started before the topology step
# (ADR-041) or stopped before its decision.
class DiscoveryResult(ContractModel):
    tenant: Slug
    run_id: RunId
    pack: NonEmpty | None
    plan_source: PlanSource | None
    plan_reason: NonEmpty | None
    domains: tuple[DomainResult, ...]
    status: Literal["completed", "aborted"]
    abort_reason: NonEmpty | None = None
    answers: tuple[HumanAnswer, ...] = ()
    providers: ProviderResolution | None = None
    topology: TopologyDecision | None = None
    foundation: FoundationResult | None = None
    snapshot: SnapshotDecision | None = None
    # Each unknown with the investigator's finding; its decision is among the answers (ADR-050).
    unknowns: tuple[InvestigatedUnknown, ...] = ()
    # The Mapping Agent's proposals with the human's verdict (ADR-052).
    mappings: tuple[DecidedMapping, ...] = ()
    # Every source identity's fate on the target (ADR-053).
    identities: tuple[IdentityLink, ...] = ()
    # Effective access compiled to GitHub, with the widening answers applied (ADR-054).
    access: AccessSummary | None = None
    # What already exists in the target organization (ADR-055).
    target_snapshot: TargetSnapshot | None = None
    # Each desired object's class against the snapshot, with the humans' answers (ADR-056).
    reconcile: ReconcileSummary | None = None
    # The plan's operations by level, and what a human's answer dropped (ADR-057).
    org_dag: OrgDagSummary | None = None
    # Lanes, waves and quiet windows (ADR-058).
    waves: WavesSummary | None = None
    # What every write would do, and the unapproved plan manifest's hash (ADR-059).
    dry_run: DryRunSummary | None = None
    # The plan review's findings (ADR-061).
    plan_review: PlanReviewResult | None = None
    # The sealed plan with its diff, and how its approvers answered (ADR-060).
    plan: SealedPlan | None = None
    plan_approval: PlanApproval | None = None

    @model_validator(mode="after")
    def _reason_when_aborted(self) -> Self:
        if (self.status == "aborted") != (self.abort_reason is not None):
            raise ValueError("abort_reason is set exactly when the run is aborted")
        return self

    @model_validator(mode="after")
    def _domains_need_a_plan(self) -> Self:
        if (self.pack is None) != (self.plan_source is None):
            raise ValueError("a plan has both its pack and its source")
        if self.pack is None and (self.domains or self.plan_reason):
            raise ValueError("a result without a plan has no domains and no plan reason")
        return self

    @property
    def records(self) -> int:
        return sum(domain.records for domain in self.domains)

    @property
    def failures(self) -> int:
        return sum(len(domain.failures) for domain in self.domains)
