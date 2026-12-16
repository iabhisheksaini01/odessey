import asyncio
from collections.abc import Callable, Collection, Sequence
from datetime import timedelta
from typing import Any, Literal

from temporalio import workflow
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.exceptions import TimeoutError as TemporalTimeoutError

with workflow.unsafe.imports_passed_through():
    from urmp_contracts.access_run import AccessSummary, ComputeAccess, RecordAccess, Widening
    from urmp_contracts.bulk import SnapshotApproval, SnapshotDecision, SnapshotPlan
    from urmp_contracts.canonical.entity import Domain
    from urmp_contracts.checklist import ChecklistItem, RaisedChecklist
    from urmp_contracts.digest import sha256_hex
    from urmp_contracts.discovery import (
        PROJECT_SCOPE,
        ActivityTimeouts,
        DecidedDomainPlan,
        DiscoverDomainInput,
        DiscoveryResult,
        DomainPlan,
        DomainResult,
        DomainTask,
        EntityExtractionPlan,
        EntityFailure,
        EntityInvocation,
        EntitySetRef,
        Exclusion,
        PlanSkip,
        RunInput,
        Scope,
        SnapshotRequest,
    )
    from urmp_contracts.dry_run import DryRunPlan, DryRunSummary
    from urmp_contracts.errors import UrmpError
    from urmp_contracts.foundation import FoundationApproval, FoundationReport, FoundationResult
    from urmp_contracts.human import (
        MAX_QUESTION,
        Abort,
        AnswerChecklist,
        AnswerDecision,
        ApprovePlan,
        ApproveRule,
        Decision,
        HumanAnswer,
        Pause,
        Progress,
        Reminder,
        RequestKind,
        Resume,
        RunStatus,
    )
    from urmp_contracts.identity_map import (
        IdentityLink,
        RecordIdentities,
        ResolvedIdentities,
        ResolveIdentities,
    )
    from urmp_contracts.mapping_proposals import (
        DecidedMapping,
        FindUnmapped,
        ProposedMapping,
        ProposeMapping,
        UnmappedFound,
    )
    from urmp_contracts.mapping_run import MappingContext
    from urmp_contracts.org_dag import BuildOrgDag, OrgDagSummary, SourceAnswer
    from urmp_contracts.plan_review import PlanReviewResult, ReviewPlan, SourceChoice
    from urmp_contracts.plan_seal import (
        PendingPlan,
        PlanApproval,
        RecordPlanApproval,
        SealedPlan,
        SealPlan,
    )
    from urmp_contracts.providers import Constraint, ProviderResolution
    from urmp_contracts.reconcile import (
        ReconcileAnswer,
        ReconcileEntities,
        ReconcileItem,
        ReconcileSummary,
        RecordReconcile,
        SourceAsk,
        reconcile_decision_id,
        source_decision_id,
    )
    from urmp_contracts.rule_validation import (
        RULE_LEARNING,
        GeneratedRules,
        GenerateRules,
        ValidateRuleInput,
        validation_run_id,
        validation_workflow_id,
    )
    from urmp_contracts.rules import RuleHit
    from urmp_contracts.runs import RunStatusChange
    from urmp_contracts.scope import ALL, SCOPE_DECISION, SELECTED
    from urmp_contracts.target_snapshot import (
        PlannedTargetReads,
        PlanTargetReads,
        SnapshotTarget,
        TargetSnapshot,
    )
    from urmp_contracts.tool_errors import ACTIVITY_TIMEOUT, Escalation
    from urmp_contracts.topology import (
        ProjectException,
        ProjectRef,
        TopologyDecision,
        TopologyQuestion,
    )
    from urmp_contracts.unknowns import (
        FindUnknowns,
        InvestigatedUnknown,
        InvestigateUnknown,
        UnknownsFound,
    )
    from urmp_contracts.waves import PlanWaves, WavesSummary

    from urmp_control.engines.identity import choices as identity_choices
    from urmp_control.engines.identity import decided_link
    from urmp_control.temporal.errors import ACTIVITY_RETRY_POLICY, control_error
    from urmp_control.temporal.human import APPROVE, HumanGate
    from urmp_control.temporal.story import (
        access_story,
        answer_story,
        approval_story,
        checklist_story,
        decided_mappings_story,
        domain_story,
        dry_run_story,
        foundation_story,
        identities_story,
        learned_rules_story,
        mappings_story,
        org_dag_story,
        org_story,
        providers_story,
        reconcile_story,
        result_story,
        review_story,
        seal_story,
        settled_identities_story,
        snapshot_story,
        target_reads_story,
        target_snapshot_story,
        topology_story,
        unknowns_story,
        waves_story,
    )

# WF1 up to discovery and its DiscoverDomain child (doc 10, 5.1 and 5.5; ADR-035). Workflow code
# only orders activities and children: no I/O, clock or randomness. Inputs and outputs are
# references and counts, so they stay inside the payload limit.
# Recorded histories must replay on this code (5.5; ADR-039): a change to the activities, children,
# timers or their order that a running workflow would see goes behind workflow.patched.
RECORD_RUN = "record_run"
SET_RUN_STATUS = "set_run_status"
RESOLVE_PROVIDERS = "resolve_providers"
PLAN_DOMAINS = "plan_domains"
PLAN_DOMAIN = "plan_domain"
EXTRACT_ENTITY = "extract_entity"
SEND_REMINDER = "send_reminder"
# What a human may do with a failed invocation (doc 10, 5.3; ADR-037).
RETRY = "retry"
EXCLUDE = "exclude"
# What a human may do with a hard stop from provider resolution (doc 10, 6.1; ADR-040).
ACCEPT = "accept"
STOP = "stop"
# Provider resolution runs after the run is recorded, in runs started on this code (ADR-039).
RESOLVE_PATCH = "resolve-providers"
# The topology decision (doc 10, 6.2; ADR-041) runs after provider resolution and gives the run
# its scopes: every project the org lists, less those a human excludes.
PROPOSE_TOPOLOGY = "propose_topology"
RECORD_TOPOLOGY = "record_topology"
TOPOLOGY_PATCH = "topology-decision"
TOPOLOGY_DECISION = "dec:topology"
TOPOLOGIES = ("A", "B", "C")
INCLUDE = "include"
OWN_ORG = "own_org"
# The target foundation (doc 10, 6.3; ADR-043) runs after the topology decision: a dry-run check,
# then one decision on the manifest of its writes. Skipping is the default: nothing is written
# to the target unless an approver chooses to.
CHECK_FOUNDATION = "check_foundation"
APPLY_FOUNDATION = "apply_foundation"
FOUNDATION_PATCH = "target-foundation"
FOUNDATION_DECISION = "dec:foundation"
APPLY = "apply"
SKIP = "skip"
# The org plan (doc 10, 7.2; ADR-045) is decided after it is proposed: one decision on the
# hierarchy, the Org Supervisor's or the catalog's, and one per domain or entity it proposes to
# skip. Keeping is the default: a skip leaves part of the org undiscovered.
RECORD_DOMAIN_PLAN = "record_domain_plan"
# The run's story keeps its last lines when it outgrows the UI's details field.
STORY_LIMIT = 8000
DOMAIN_PLAN_PATCH = "domain-hierarchy"
DOMAIN_DECISION = "dec:domains"
CATALOG = "catalog"
KEEP = "keep"
# Bulk snapshots (doc 10, 7.1; ADR-044) are settled after the domains are planned: one decision
# on the manifest of every bulk job the plans hold. Approving is the default, since a snapshot
# only reads the source; skipped, the bulk invocations are reported as skipped.
PREPARE_SNAPSHOTS = "prepare_snapshots"
APPROVE_SNAPSHOTS = "approve_snapshots"
SNAPSHOT_PATCH = "snapshot-decision"
# What discovery could not read becomes a checklist item for an operator (doc 10, 7.4; ADR-049):
# the run records it and goes on, and asks no retry or exclude decision for it, since reading
# again would fail the same way. Answers come through answer_checklist while the run is open.
CHECKLIST_PATCH = "checklist-items"
RECORD_CHECKLIST = "record_checklist"
# After discovery, the skills' rules find unknown records; the Unknown Investigator classifies
# each with evidence, and a human confirms or rejects every finding (doc 10, 7.4; ADR-050).
UNKNOWNS_PATCH = "unknown-investigation"
# The run facts map rules read in `when` (doc 10, 8.1; ADR-051): topology, target and the
# decisions answered so far, saved once before discovery maps anything.
MAPPING_CONTEXT_PATCH = "mapping-context"
# After discovery, the Mapping Agent proposes for every unmapped item in the mapping queue and a
# human approves or rejects each proposal (doc 10, 8.2; ADR-052).
MAPPINGS_PATCH = "mapping-proposals"
# Then every source identity gets a fate by the resolution ladder; a human decides each one the
# rules leave waiting (guests, unknown kinds, ambiguous ones) (doc 10, 8.3; ADR-053).
IDENTITIES_PATCH = "identity-resolution"
# Then effective access is computed and compiled to GitHub; a human decides every principal whose
# GitHub role would be wider than its ADO permissions (doc 10, 8.4; ADR-054).
ACCESS_PATCH = "effective-access"
COMPUTE_ACCESS = "compute_access"
RECORD_ACCESS = "record_access"
DOWNGRADE = "downgrade"
ACCEPT_ADMIN = "accept_admin"
# Then the target is read before anything is written: the Target Supervisor picks the target
# skills, and a service principal reads them (doc 10, 9.1; ADR-055).
TARGET_SNAPSHOT_PATCH = "target-snapshot"
PLAN_TARGET_READS = "plan_target_reads"
SNAPSHOT_TARGET = "snapshot_target"
# Then each desired object is classified against the snapshot; a human decides each conflict and
# drift, with a safe default (doc 10, 9.2; ADR-056).
RECONCILE_PATCH = "reconcile"
RECONCILE = "reconcile_entities"
RECORD_RECONCILE = "record_reconcile"
# Then the plan's operations: one per action, ordered by level and edge (doc 10, 10.1; ADR-057).
ORG_DAG_PATCH = "org-dag"
BUILD_ORG_DAG = "build_org_dag"
# Before the DAG, a human chooses about each desired object its skill asks about, such as a
# repository disabled in ADO (doc 10, 12.3; ADR-070); one left unanswered takes its default.
SOURCE_OPTIONS_PATCH = "source-options"
SCOPE_PATCH = "scope-selection"
# Then lanes, waves and quiet windows (doc 10, 10.2; ADR-058).
WAVES_PATCH = "waves"
PLAN_WAVES = "plan_waves"
# Then every write in dry run, sealed in an unapproved plan manifest (doc 10, 10.3; ADR-059).
DRY_RUN_PATCH = "dry-run"
DRY_RUN_PLAN = "dry_run_plan"
# Then the plan is sealed, diffed and approved by the profile's number of approvers, none of
# them the run's starter (doc 10, 10.4; ADR-060).
SEAL_PATCH = "seal-plan"
# Before sealing, the plan is reviewed: rule findings and the Plan Reviewer's; its digest is
# sealed and approvers acknowledge its high findings (doc 10, 10.5; ADR-061).
REVIEW_PATCH = "plan-review"
REVIEW_PLAN = "review_plan"
# Between review and seal, the gate (doc 10, 10.6; ADR-062): blocking checklist items answered,
# each pending rule deferred or the plan held, and no critical finding.
GATE_PATCH = "plan-gate"
# After the mappings are decided, each pending rule becomes a rule version and its sandbox
# validation starts on its own; the run does not wait for it (doc 10, 11.3; ADR-065).
LEARN_PATCH = "rule-learning"
GENERATE_RULES = "generate_rules"
VALIDATE_RULE = "ValidateRule"
DEFER = "defer"
HOLD = "hold"
PLAN_GATE = "rule:plan-gate"
SEAL_PLAN = "seal_plan"
RECORD_PLAN_APPROVAL = "record_plan_approval"
MAX_ABORT_REASON = 500
RESOLVE_IDENTITIES = "resolve_identities"
RECORD_IDENTITIES = "record_identities"
FIND_UNMAPPED = "find_unmapped"
PROPOSE_MAPPING = "propose_mapping"
RECORD_MAPPING_CONTEXT = "record_mapping_context"
FIND_UNKNOWNS = "find_unknowns"
INVESTIGATE_UNKNOWN = "investigate_unknown"
CONFIRM = "confirm"
REJECT = "reject"
SNAPSHOT_DECISION = "dec:snapshot"


def _options(timeouts: ActivityTimeouts) -> dict[str, Any]:
    return {
        "start_to_close_timeout": timedelta(seconds=timeouts.attempt_seconds),
        "schedule_to_close_timeout": timedelta(seconds=timeouts.total_seconds),
        "retry_policy": ACTIVITY_RETRY_POLICY,
    }


# An invocation that cannot finish is a failure of its entity, not of the domain: it is
# reported with its error code and that code's escalation (doc 10, 5.2; ADR-036), and the other
# invocations carry on. Activities raise only ApplicationErrors with a code, so any other cause
# is Temporal's: attempts that ran out of time, or something unknown, held for a human.
def entity_failure(invocation: EntityInvocation, failure: ActivityError) -> EntityFailure:
    cause = failure.cause
    if isinstance(cause, ApplicationError) and cause.type:
        return EntityFailure.of(invocation, cause.type, cause.message)
    if isinstance(cause, TemporalTimeoutError):
        return EntityFailure.of(invocation, ACTIVITY_TIMEOUT, str(cause))
    name = type(cause).__name__ if cause is not None else type(failure).__name__
    return EntityFailure.of(invocation, UrmpError.code, name)


@workflow.defn(name="DiscoverDomain")
class DiscoverDomain:
    @workflow.run
    async def run(self, task: DiscoverDomainInput) -> DomainResult:
        options = _options(task.run.timeouts)
        planned = await workflow.execute_activity(
            PLAN_DOMAIN,
            task,
            result_type=EntityExtractionPlan,
            summary=f"Domain supervisor (AI) picks extraction modes for {task.task.domain}",
            **options,
        )
        plan = planned.without(task.excluded).with_snapshot(task.snapshot)
        workflow.set_current_details("\n".join(domain_story(plan)))
        outcomes = await asyncio.gather(*(self._extract(i, options) for i in plan.invocations))
        refs = [o for o in outcomes if isinstance(o, EntitySetRef)]
        failures = [o for o in outcomes if isinstance(o, EntityFailure)]
        return DomainResult.collect(plan, refs, failures)

    async def _extract(
        self, invocation: EntityInvocation, options: dict[str, Any]
    ) -> EntitySetRef | EntityFailure:
        try:
            scope = ", ".join(invocation.scope.values())
            ref: EntitySetRef = await workflow.execute_activity(
                EXTRACT_ENTITY,
                invocation,
                result_type=EntitySetRef,
                summary=f"Extract {invocation.skill} for {scope} ({invocation.mode})",
                **options,
            )
        except ActivityError as failure:
            return entity_failure(invocation, failure)
        return ref


# Every failed invocation becomes a decision (doc 10, 5.3; ADR-037). Findings and the
# remediation loop (13.4) are not built, so a human answers each one; the escalation is shown.
def discovery_decision(run: RunInput, failure: EntityFailure, round_: int) -> Decision:
    question = (
        f"{failure.skill} failed with {failure.code} ({failure.escalation}): {failure.message}"
    )
    return Decision(
        id=f"dec:discover:{failure.invocation_id}:{round_}",
        run_id=run.run_id,
        question=question[:MAX_QUESTION],
        options=(RETRY, EXCLUDE),
        default=RETRY,
        evidence=(failure.invocation_id,),
    )


# Confirming is the default when the investigator named a classification; an unclear one has
# nothing to confirm, so rejecting it is.
def unknown_decision(run: RunInput, item: InvestigatedUnknown) -> Decision:
    unknown, finding = item.unknown, item.finding
    who = "the Unknown Investigator (AI)" if item.source == "agent" else "its fallback"
    producer = f", produced by {finding.producer}" if finding.producer else ""
    evidence = f" Evidence: {'; '.join(finding.evidence)}." if finding.evidence else ""
    text = (
        f"Unknown {unknown.kind} in {unknown.record_id}: {who} classifies it "
        f"{finding.classification}{producer}. {finding.reason}{evidence} Confirm?"
    )
    return Decision(
        id=f"dec:unknown:{unknown.id}",
        run_id=run.run_id,
        question=text if len(text) <= MAX_QUESTION else text[: MAX_QUESTION - 3] + "...",
        options=(CONFIRM, REJECT),
        default=CONFIRM if finding.classification != "unclear" else REJECT,
        evidence=(unknown.record_id,),
    )


# Approving is the default when the agent proposed a form; a gap has nothing to approve. A
# proposal from the rule library is still asked, with the rule's record (ADR-064).
def mapping_decision(run: RunInput, item: ProposedMapping) -> Decision:
    p = item.proposal
    hit = item.used_rule()
    if hit is not None:
        return _rule_mapping_decision(run, item, hit)
    who = "the Mapping Agent (AI)" if item.source == "agent" else "its fallback"
    via = p.github_lowering
    lowered = f" via {via.ruleset_rule} ({via.level}, {via.target})" if via else ""
    caveats = f" Caveats: {'; '.join(p.caveats)}." if p.caveats else ""
    waits = " Approved, it waits for sandbox validation as a pending rule." if (
        p.proposed_ir is not None and p.needs_sandbox()
    ) else ""  # fmt: skip
    text = (
        f"Unmapped {item.item.entity} {p.source_signature} from {item.item.skill}: {who} "
        f"proposes {p.lowering}{lowered}, confidence {p.confidence:.2f}. {p.reason}{caveats}"
        f"{waits} Approve?"
    )
    return Decision(
        id=f"dec:mapping:{item.item.id}",
        run_id=run.run_id,
        question=text if len(text) <= MAX_QUESTION else text[: MAX_QUESTION - 3] + "...",
        options=(APPROVE, REJECT),
        default=APPROVE if p.proposed_ir is not None else REJECT,
        evidence=(item.item.id,),
    )


def _rule_mapping_decision(run: RunInput, item: ProposedMapping, hit: RuleHit) -> Decision:
    p = item.proposal
    via = p.github_lowering
    lowered = f" via {via.ruleset_rule} ({via.level}, {via.target})" if via else ""
    history = (
        f"{hit.passed_validations} passed and {hit.failed_validations} failed sandbox runs, "
        f"approved by {hit.approved_by}"
    )
    if hit.similarity is None:
        how = (
            f"approved rule {hit.rule} from the rule library matches its signature exactly "
            f"({history}) and maps it {p.lowering}{lowered}. Approve applies the rule."
        )
    else:
        how = (
            f"approved rule {hit.rule} from the rule library is {hit.similarity:.2f} similar "
            f"({history}) and would map it {p.lowering}{lowered}. Approved, it waits for a "
            "sandbox run on this item as a pending rule."
        )
    text = (
        f"Unmapped {item.item.entity} {p.source_signature} from {item.item.skill}: {how} Approve?"
    )
    return Decision(
        id=f"dec:mapping:{item.item.id}",
        run_id=run.run_id,
        question=text if len(text) <= MAX_QUESTION else text[: MAX_QUESTION - 3] + "...",
        options=(APPROVE, REJECT),
        default=APPROVE,
        evidence=(item.item.id, str(hit.rule)),
    )


def identity_decision(run: RunInput, link: IdentityLink) -> Decision:
    options, default = identity_choices(link)
    target = link.target
    offers = []
    if target.outside_collaborator:
        offers.append(f"outside collaborator on {', '.join(target.repos) or 'no repository'}")
    if link.proposed is not None:
        login = f" to {target.github_login}" if target.github_login else ""
        offers.append(
            f"the Identity Agent (AI) proposes {link.proposed}{login}, confidence "
            f"{link.confidence:.2f}"
        )
    why = "; ".join((*link.notes, *offers))
    text = f"Identity {link.name or link.identity_id} ({link.kind}): {why}. Choose its fate."
    key = sha256_hex(link.identity_id.encode())[:24]
    return Decision(
        id=f"dec:identity:{key}",
        run_id=run.run_id,
        question=text if len(text) <= MAX_QUESTION else text[: MAX_QUESTION - 3] + "...",
        options=options,
        default=default,
        evidence=(link.identity_id,),
    )


# Effective access needs the run's access entries: without them every rule would claim nobody
# holds a right, when nothing was read.
def computes_access(plan: DomainPlan) -> bool:
    return any(task.domain is Domain.ACCESS for task in plan.domains)


# A conflict or a drift: never overwrite blindly (doc 10, 9.2).
def reconcile_decision(run: RunInput, item: ReconcileItem) -> Decision:
    why = "is ours but was changed on GitHub" if item.classification == "drift" else (
        "exists on GitHub and is not ours"
    )  # fmt: skip
    text = (
        f"{item.label} {why}: {item.detail}. Choose one of: {', '.join(item.options)}"
        f" (safe default {item.default})."
    )
    return Decision(
        id=reconcile_decision_id(item.entity, item.key),
        run_id=run.run_id,
        question=text if len(text) <= MAX_QUESTION else text[: MAX_QUESTION - 3] + "...",
        options=item.options,
        default=item.default,
        needs_reason=item.needs_reason,
        evidence=item.sources,
    )


def source_decision(run: RunInput, ask: SourceAsk) -> Decision:
    text = (f"{ask.label} {ask.question} Choose one of: {', '.join(ask.options)}"
            f" (safe default {ask.default}).")  # fmt: skip
    return Decision(
        id=source_decision_id(ask.entity, ask.key),
        run_id=run.run_id,
        question=text if len(text) <= MAX_QUESTION else text[: MAX_QUESTION - 3] + "...",
        options=ask.options,
        default=ask.default,
        needs_reason=ask.needs_reason,
        evidence=ask.sources,
    )


# A rule waiting for its sandbox test cannot be in a plan yet (doc 10, 10.6; ADR-062): deferring
# it leaves its operations out, on record; holding the plan stops the run.
def pending_rule_decision(run: RunInput, mapping: DecidedMapping) -> Decision:
    proposal = mapping.proposed.proposal
    text = (
        f"{proposal.source_signature} maps by a {proposal.lowering} rule (confidence "
        f"{proposal.confidence}) that still waits for its sandbox test and a rule approver. "
        "Defer it (its operations stay out of this plan, on record) or hold the plan?"
    )
    key = sha256_hex(mapping.decision_id.encode())[:24]
    return Decision(
        id=f"dec:defer:{key}",
        run_id=run.run_id,
        question=text if len(text) <= MAX_QUESTION else text[: MAX_QUESTION - 3] + "...",
        options=(DEFER, HOLD),
        default=DEFER,
        evidence=(mapping.decision_id,),
    )


# Downgrading is the default: never widen access silently (doc 10, 8.4).
def widening_decision(run: RunInput, widening: Widening) -> Decision:
    text = (
        f"{widening.name} ({widening.principal.kind}) may manage permissions in ADO without "
        f"administering on {', '.join(widening.repositories)}. On GitHub that needs admin, which "
        "also grants settings and deletion. Downgrade to maintain (loses permission management) "
        "or accept admin?"
    )
    key = sha256_hex(widening.principal.id.encode())[:24]
    return Decision(
        id=f"dec:access:{key}",
        run_id=run.run_id,
        question=text if len(text) <= MAX_QUESTION else text[: MAX_QUESTION - 3] + "...",
        options=(DOWNGRADE, ACCEPT_ADMIN),
        default=DOWNGRADE,
        evidence=(widening.principal.id,),
    )


# A hard stop the run did not accept up front (doc 10, 6.1; ADR-040). Stopping is the default:
# going on means the run takes the constraint into its plan.
def constraint_decision(run: RunInput, constraint: Constraint) -> Decision:
    return Decision(
        id=f"dec:constraint:{constraint.id}",
        run_id=run.run_id,
        question=f"{constraint.id}: {constraint.message}"[:MAX_QUESTION],
        options=(ACCEPT, STOP),
        default=STOP,
        evidence=(constraint.id,),
    )


# The topology is a human's decision (doc 10, 6.2); the proposal's recommendation is the default.
def topology_decision(run: RunInput, question: TopologyQuestion) -> Decision:
    proposal = question.proposal
    who = "Topology Agent" if question.source == "agent" else "catalog fallback"
    text = f"Topology: the {who} recommends {proposal.recommended}. {proposal.reason}"
    return Decision(
        id=TOPOLOGY_DECISION,
        run_id=run.run_id,
        question=text[:MAX_QUESTION],
        options=TOPOLOGIES,
        default=proposal.recommended,
        evidence=proposal.evidence,
    )


# One decision per project the proposal names, asked once the topology is known: only under C
# can a single project get an org of its own. Projects are named by id, since a project name may
# hold characters a decision id cannot.
def project_decision(
    run: RunInput, project: ProjectRef, exception: ProjectException, topology: str
) -> Decision:
    options = (INCLUDE, EXCLUDE, OWN_ORG) if topology == "C" else (INCLUDE, EXCLUDE)
    text = f"{project.name}: {exception.suggest} suggested. {exception.reason}"
    return Decision(
        id=f"{TOPOLOGY_DECISION}:project:{project.id}",
        run_id=run.run_id,
        question=text[:MAX_QUESTION],
        options=options,
        default=exception.suggest if exception.suggest in options else INCLUDE,
        evidence=(f"project:{project.id}",),
    )


# The question names every planned change and every item left for a human, so the approver sees
# the whole manifest in one place; the operations and the dry runs' ledger ids go with it.
def foundation_decision(run: RunInput, report: FoundationReport) -> Decision:
    writes = len(report.operations)
    lines = [f"Target foundation for {report.org}: {writes} writes ({report.manifest_hash})."]
    lines += [f"- {c.id}: {c.detail}" for c in report.checks if c.status == "change"]
    left = report.open_items()
    if left:
        lines.append("Left for a human, not blocking:")
        lines += [f"- {c.id} ({c.status}): {c.detail}" for c in left]
    text = "\n".join(lines)
    return Decision(
        id=FOUNDATION_DECISION,
        run_id=run.run_id,
        question=text if len(text) <= MAX_QUESTION else text[: MAX_QUESTION - 3] + "...",
        options=(SKIP, APPLY),
        default=SKIP,
        evidence=tuple(e for c in report.checks if c.status == "change" for e in c.evidence),
        affects_operations=tuple(op.operation_id for op in report.operations),
    )


# The question is the plan's story: the Org Supervisor's account, each planned domain in its
# proposed order with its reason and the catalog's order where it differs, the skips it
# proposes, and how much of the catalog the pack does not cover yet.
def hierarchy_decision(run: RunInput, plan: DomainPlan) -> Decision:
    text = "\n".join(org_story(plan))
    return Decision(
        id=DOMAIN_DECISION,
        run_id=run.run_id,
        question=text if len(text) <= MAX_QUESTION else text[: MAX_QUESTION - 3] + "...",
        options=(APPROVE, CATALOG),
        default=APPROVE,
    )


def skip_decision(run: RunInput, skip: PlanSkip) -> Decision:
    text = f"Skip {skip.kind} {skip.target}? The Org Supervisor suggests it: {skip.reason}"
    return Decision(
        id=f"{DOMAIN_DECISION}:skip:{skip.kind}:{skip.target}",
        run_id=run.run_id,
        question=text[:MAX_QUESTION],
        options=(KEEP, SKIP),
        default=KEEP,
        evidence=skip.evidence,
    )


def scope_decision(run: RunInput, reconciled: ReconcileSummary) -> Decision:
    counts = ", ".join(f"{n} {kind}" for kind, n in sorted(reconciled.counts.items()))
    text = (f"Choose what moves. The target was compared with what the plan wants: {counts}. "
            f"Leave objects out in the scope list, then answer {SELECTED}; {ALL} moves "
            "everything.")  # fmt: skip
    return Decision(id=SCOPE_DECISION, run_id=run.run_id, question=text[:MAX_QUESTION],
                    options=(ALL, SELECTED), default=ALL)  # fmt: skip


# The question names every job with its arguments, so the approver sees what each one reads.
def snapshot_decision(run: RunInput, plan: SnapshotPlan) -> Decision:
    lines = [f"Bulk snapshots: {len(plan.operations)} jobs ({plan.manifest_hash})."]
    lines += [f"- {op.tool} {op.args}" for op in plan.operations]
    text = "\n".join(lines)
    return Decision(
        id=SNAPSHOT_DECISION,
        run_id=run.run_id,
        question=text if len(text) <= MAX_QUESTION else text[: MAX_QUESTION - 3] + "...",
        options=(APPROVE, SKIP),
        default=APPROVE,
        evidence=tuple(dict.fromkeys(op.invocation_id for op in plan.operations)),
        affects_operations=tuple(op.operation_id for op in plan.operations),
    )


def project_scopes(decision: TopologyDecision, question: TopologyQuestion) -> tuple[Scope, ...]:
    return tuple({PROJECT_SCOPE: p.name} for p in decision.included(question.projects))


# An abort is shown as soon as it is accepted, though the step in flight finishes first.
def run_progress(
    status: RunStatus, gate: HumanGate, domains: int, results: Collection[DomainResult]
) -> Progress:
    aborted = gate.aborted
    return Progress(
        status="aborted" if aborted else status,
        paused=gate.paused,
        domains=domains,
        domains_done=len(results),
        sets=sum(r.sets for r in results),
        records=sum(r.records for r in results),
        failures=sum(len(r.failures) for r in results),
        pending_decisions=len(gate.pending_decisions()),
        abort_reason=aborted.reason if aborted else None,
    )


def _child_id(parent: str, domain: str, round_: int) -> str:
    return f"{parent}.{domain}" if round_ == 1 else f"{parent}.{domain}.{round_}"


# Updates refuse what the gate refuses; validators run before an update is accepted, so a
# refused update never reaches the history.
def _as_update[T](step: Callable[[], T]) -> T:
    try:
        return step()
    except UrmpError as error:
        raise control_error(error, attempt=1) from None


def _ignored(signal: str) -> None:
    workflow.logger.warning("signal ignored signal=%s: the sender lacks the operator role", signal)


# WF1 up to discovery (ADR-035) with its human gate (ADR-037). Each round discovers its
# domains, asks a decision for every failure and waits; domains with a decision run again, with
# excluded invocations skipped and stored sets found without reading. Pause and abort take
# effect between steps: a running child finishes first.
@workflow.defn(name="WF1_DiscoverPlanOrg")
class DiscoverPlanOrg:
    @workflow.init
    def __init__(self, run: RunInput) -> None:
        self._gate = HumanGate(run.started_by, run.roles)
        self._status: RunStatus = "discovering"
        self._domains = 0
        self._results: dict[str, DomainResult] = {}
        self._story: list[str] = []
        self._raised: dict[str, ChecklistItem] = {}
        self._sealed: SealedPlan | None = None
        self._scoped = False
        self._source_choices: list[SourceChoice] = []

    @workflow.run
    async def run(self, run: RunInput) -> DiscoveryResult:
        await workflow.execute_activity(RECORD_RUN, run, **_options(run.timeouts))
        providers: ProviderResolution | None = None
        if workflow.patched(RESOLVE_PATCH):
            # A run started paused reads nothing, not even its providers, until resumed.
            if await self._may_continue():
                providers = await workflow.execute_activity(
                    RESOLVE_PROVIDERS,
                    run,
                    result_type=ProviderResolution,
                    summary="Resolve providers: probe source and target (rule, no AI)",
                    **_options(run.timeouts),
                )
                self._tell(providers_story(providers))
                stopped = await self._settle_constraints(run, providers)
            else:
                stopped = None
            ended = stopped or self._gate.aborted
            if ended is not None:
                return await self._end_before_plan(run, providers, ended)
        topology: TopologyDecision | None = None
        if workflow.patched(TOPOLOGY_PATCH):
            decided = await self._decide_topology(run)
            if isinstance(decided, Abort):
                return await self._end_before_plan(run, providers, decided)
            topology, run = decided
        foundation: FoundationResult | None = None
        if workflow.patched(FOUNDATION_PATCH):
            settled = await self._settle_foundation(run)
            if isinstance(settled, Abort):
                return await self._end_before_plan(run, providers, settled, topology)
            foundation = settled
        plan = await workflow.execute_activity(
            PLAN_DOMAINS,
            run,
            result_type=DomainPlan,
            summary="Org Supervisor (AI) proposes the domain hierarchy and skips",
            **_options(run.timeouts),
        )
        self._tell(org_story(plan))
        # An abort during the hierarchy decision ends the run with the proposed plan.
        if workflow.patched(DOMAIN_PLAN_PATCH):
            plan = await self._decide_domains(run, plan)
        self._domains = len(plan.domains)
        snapshot: SnapshotDecision | None = None
        # An abort during the snapshot decision ends the run with its plan and no domains.
        if workflow.patched(SNAPSHOT_PATCH):
            snapshot = await self._settle_snapshot(run, plan)
        if workflow.patched(MAPPING_CONTEXT_PATCH) and plan.domains:
            decisions = {a.key: a.choice for a in self._gate.answers() if a.kind == "decision"}
            target = providers.target if providers is not None else None
            context = MappingContext.of(run.tenant, run.run_id, target, topology, decisions)
            await workflow.execute_activity(
                RECORD_MAPPING_CONTEXT,
                context,
                summary="Record the run facts map rules read (rule, no AI)",
                **_options(run.timeouts),
            )
        excluded: list[Exclusion] = []
        tasks = plan.domains
        round_ = 1
        checklist = workflow.patched(CHECKLIST_PATCH)
        while True:
            going = await self._discover(run, plan, tasks, excluded, round_, snapshot)
            if checklist:
                await self._raise_checklist(run, tasks)
            if not going:
                break
            asked = [
                (task.domain, failure, discovery_decision(run, failure, round_))
                for task in tasks
                for failure in self._results[task.domain].failures
                if not (checklist and failure.escalation is Escalation.CHECKLIST)
            ]
            if not asked:
                break
            for _, _, decision in asked:
                self._gate.ask(decision)
            if not await self._await_answers(run, [d.id for _, _, d in asked]):
                break
            self._tell_answers([d.id for _, _, d in asked])
            for _, failure, decision in asked:
                answer = self._gate.answered("decision", decision.id)
                if answer is not None and answer.choice == EXCLUDE:
                    excluded.append(
                        Exclusion(invocation_id=failure.invocation_id, decision_id=decision.id)
                    )
            redo = {domain for domain, _, _ in asked}
            tasks = tuple(task for task in plan.domains if task.domain in redo)
            round_ += 1
            await self._set_status(run, "discovering")
        unknowns: tuple[InvestigatedUnknown, ...] = ()
        if workflow.patched(UNKNOWNS_PATCH) and plan.domains:
            unknowns = await self._settle_unknowns(run, plan)
        mappings: tuple[DecidedMapping, ...] = ()
        if workflow.patched(MAPPINGS_PATCH) and plan.domains:
            mappings = await self._settle_mappings(run, plan)
        if any(m.status == "pending_rule" for m in mappings) and workflow.patched(LEARN_PATCH):
            await self._learn_rules(run, plan, mappings)
        identities: tuple[IdentityLink, ...] = ()
        if workflow.patched(IDENTITIES_PATCH) and plan.domains:
            identities = await self._settle_identities(run, plan)
        access: AccessSummary | None = None
        if workflow.patched(ACCESS_PATCH) and computes_access(plan):
            access = await self._settle_access(run, plan)
        target_snapshot: TargetSnapshot | None = None
        if workflow.patched(TARGET_SNAPSHOT_PATCH) and plan.domains:
            target_snapshot = await self._snapshot_target(run, plan)
        reconciled: ReconcileSummary | None = None
        if workflow.patched(RECONCILE_PATCH) and target_snapshot is not None:
            reconciled = await self._reconcile(run, plan, target_snapshot)
        if run.scope_selection and reconciled is not None and workflow.patched(SCOPE_PATCH):
            self._scoped = await self._choose_scope(run, reconciled)
        org_dag: OrgDagSummary | None = None
        if workflow.patched(ORG_DAG_PATCH) and reconciled is not None:
            org_dag = await self._org_dag(run, plan, identities, reconciled)
        waves: WavesSummary | None = None
        if workflow.patched(WAVES_PATCH) and org_dag is not None:
            waves = await self._waves(run, plan, identities, access, mappings)
        dry_run: DryRunSummary | None = None
        if workflow.patched(DRY_RUN_PATCH) and waves is not None:
            dry_run = await self._dry_run(run, plan)
        review: PlanReviewResult | None = None
        if workflow.patched(REVIEW_PATCH) and dry_run is not None:
            review = await self._review(run, plan, dry_run, waves, access, mappings)
        deferred: tuple[str, ...] | None = ()
        if workflow.patched(GATE_PATCH) and dry_run is not None:
            deferred = await self._plan_gate(run, review, mappings)
        sealed: SealedPlan | None = None
        approval: PlanApproval | None = None
        if workflow.patched(SEAL_PATCH) and dry_run is not None and deferred is not None:
            sealed, approval = await self._seal_and_approve(run, plan, dry_run, review, waves,
                                                            deferred, mappings)  # fmt: skip
        aborted = self._gate.aborted
        await self._set_status(run, "aborted" if aborted else "completed")
        return DiscoveryResult(
            tenant=run.tenant,
            run_id=run.run_id,
            pack=plan.pack,
            plan_source=plan.source,
            plan_reason=plan.reason,
            domains=tuple(
                self._results[task.domain]
                for order in plan.orders()
                for task in order
                if task.domain in self._results
            ),
            status="aborted" if aborted else "completed",
            abort_reason=aborted.reason if aborted else None,
            answers=self._gate.answers(),
            providers=providers,
            topology=topology,
            foundation=foundation,
            snapshot=snapshot,
            unknowns=unknowns,
            mappings=mappings,
            identities=identities,
            access=access,
            target_snapshot=target_snapshot,
            reconcile=reconciled,
            org_dag=org_dag,
            waves=waves,
            dry_run=dry_run,
            plan_review=review,
            plan=sealed,
            plan_approval=approval,
        )

    # Every unknown is investigated in parallel, then each finding waits for its decision. An
    # abort during the wait ends it; the findings are still in the result.
    async def _settle_unknowns(
        self, run: RunInput, plan: DomainPlan
    ) -> tuple[InvestigatedUnknown, ...]:
        if not await self._may_continue():
            return ()
        options = _options(run.timeouts)
        found = await workflow.execute_activity(
            FIND_UNKNOWNS,
            FindUnknowns(tenant=run.tenant, run_id=run.run_id, pack=plan.pack),
            result_type=UnknownsFound,
            summary="Find unknowns in the discovered records (rule, no AI)",
            **options,
        )
        if not found.unknowns:
            return ()
        investigated = tuple(
            await asyncio.gather(
                *(
                    workflow.execute_activity(
                        INVESTIGATE_UNKNOWN,
                        InvestigateUnknown(
                            tenant=run.tenant, run_id=run.run_id, pack=plan.pack, unknown=unknown
                        ),
                        result_type=InvestigatedUnknown,
                        summary=f"Unknown Investigator (AI) classifies {unknown.kind} {unknown.id}",
                        **options,
                    )
                    for unknown in found.unknowns
                )
            )
        )
        self._tell(unknowns_story(investigated))
        asked = [unknown_decision(run, item) for item in investigated]
        for decision in asked:
            self._gate.ask(decision)
        if await self._await_answers(run, [d.id for d in asked]):
            self._tell_answers([d.id for d in asked])
        return investigated

    # Every unmapped item gets a proposal in parallel, then each waits for its decision. An abort
    # during the wait ends it with no verdicts.
    async def _settle_mappings(self, run: RunInput, plan: DomainPlan) -> tuple[DecidedMapping, ...]:
        if not await self._may_continue():
            return ()
        options = _options(run.timeouts)
        found = await workflow.execute_activity(
            FIND_UNMAPPED,
            FindUnmapped(tenant=run.tenant, run_id=run.run_id, pack=plan.pack),
            result_type=UnmappedFound,
            summary="Find unmapped items in the mapping queue (rule, no AI)",
            **options,
        )
        if not found.items:
            return ()
        proposed = await asyncio.gather(
            *(
                workflow.execute_activity(
                    PROPOSE_MAPPING,
                    ProposeMapping(tenant=run.tenant, run_id=run.run_id, pack=plan.pack, item=item),
                    result_type=ProposedMapping,
                    summary=f"Mapping Agent (AI) proposes for {item.entity} {item.id}",
                    **options,
                )
                for item in found.items
            )
        )
        self._tell(mappings_story(proposed))
        asked = [(item, mapping_decision(run, item)) for item in proposed]
        for _, decision in asked:
            self._gate.ask(decision)
        if not await self._await_answers(run, [d.id for _, d in asked]):
            return ()
        self._tell_answers([d.id for _, d in asked])
        decided = tuple(
            DecidedMapping.of(item, decision.id, self._choice(decision.id) == APPROVE)
            for item, decision in asked
        )
        self._tell(decided_mappings_story(decided))
        return decided

    async def _learn_rules(
        self, run: RunInput, plan: DomainPlan, mappings: Sequence[DecidedMapping]
    ) -> None:
        pending = tuple(m for m in mappings if m.status == "pending_rule")
        generated = await workflow.execute_activity(
            GENERATE_RULES,
            GenerateRules(tenant=run.tenant, run_id=run.run_id, pack=plan.pack, mappings=pending),
            result_type=GeneratedRules,
            summary="Store each pending rule in the rule library (rule, no AI)",
            **_options(run.timeouts),
        )
        started = []
        for rule in generated.rules:
            child = validation_run_id(run.run_id, rule)
            workflow_id = validation_workflow_id(run.tenant, child)
            task = ValidateRuleInput(
                tenant=run.tenant, run_id=child, rule=rule, pack=plan.pack,
                workflow_id=workflow_id, origin_run_id=run.run_id, started_by=RULE_LEARNING,
                roles=run.roles, timeouts=run.timeouts, reminder_seconds=run.reminder_seconds,
            )  # fmt: skip
            await workflow.start_child_workflow(
                VALIDATE_RULE, task, id=workflow_id,
                parent_close_policy=workflow.ParentClosePolicy.ABANDON,
            )  # fmt: skip
            started.append((rule, workflow_id))
        self._tell(learned_rules_story(started, generated.skipped))

    # The ladder's links, then a decision for each one waiting for a human. The settled links go
    # into the identity map; an abort during the wait records nothing.
    async def _settle_identities(self, run: RunInput, plan: DomainPlan) -> tuple[IdentityLink, ...]:
        if not await self._may_continue():
            return ()
        options = _options(run.timeouts)
        resolved = await workflow.execute_activity(
            RESOLVE_IDENTITIES,
            ResolveIdentities(tenant=run.tenant, run_id=run.run_id, pack=plan.pack),
            result_type=ResolvedIdentities,
            summary="Resolve identities: the ladder (rule), the Identity Agent (AI) if ambiguous",
            **options,
        )
        self._tell(identities_story(resolved))
        waiting = [link for link in resolved.links if link.decision == "needs_human_decision"]
        asked = [(link, identity_decision(run, link)) for link in waiting]
        for _, decision in asked:
            self._gate.ask(decision)
        links = list(resolved.links)
        if asked:
            if not await self._await_answers(run, [d.id for _, d in asked]):
                return tuple(links)
            self._tell_answers([d.id for _, d in asked])
            settled = {
                link.identity_id: decided_link(link, self._choice(d.id), resolved.members)
                for link, d in asked
            }
            links = [settled.get(link.identity_id, link) for link in links]
            self._tell(settled_identities_story(list(settled.values())))
        recorded = RecordIdentities(tenant=run.tenant, run_id=run.run_id, links=tuple(links))
        await workflow.execute_activity(
            RECORD_IDENTITIES,
            recorded,
            summary="Record the settled identity links in the identity map",
            **options,
        )
        return tuple(links)

    # Compute, a decision per widening principal, then the records with the answers applied. An
    # abort during the wait stores nothing.
    async def _settle_access(self, run: RunInput, plan: DomainPlan) -> AccessSummary | None:
        if not await self._may_continue():
            return None
        options = _options(run.timeouts)
        computed: AccessSummary = await workflow.execute_activity(
            COMPUTE_ACCESS,
            ComputeAccess(tenant=run.tenant, run_id=run.run_id, pack=plan.pack),
            result_type=AccessSummary,
            summary="Compute effective access and compile it to GitHub (rule, no AI)",
            **options,
        )
        self._tell(access_story(computed))
        asked = [(w, widening_decision(run, w)) for w in computed.widening]
        for _, decision in asked:
            self._gate.ask(decision)
        if asked:
            if not await self._await_answers(run, [d.id for _, d in asked]):
                return computed
            self._tell_answers([d.id for _, d in asked])
        narrowed = tuple(w.principal.id for w, d in asked if self._choice(d.id) == DOWNGRADE)
        recorded: AccessSummary = await workflow.execute_activity(
            RECORD_ACCESS,
            RecordAccess(tenant=run.tenant, run_id=run.run_id, pack=plan.pack, downgraded=narrowed),
            result_type=AccessSummary,
            summary="Record effective access, grants and branch rules",
            **options,
        )
        if narrowed:
            self._tell([f"  downgraded to maintain by a human: {len(narrowed)} principals"])
        return recorded

    async def _snapshot_target(self, run: RunInput, plan: DomainPlan) -> TargetSnapshot | None:
        if not await self._may_continue():
            return None
        options = _options(run.timeouts)
        planned: PlannedTargetReads = await workflow.execute_activity(
            PLAN_TARGET_READS,
            PlanTargetReads(tenant=run.tenant, run_id=run.run_id, pack=plan.pack),
            result_type=PlannedTargetReads,
            summary="Pick the target skills the snapshot reads (Target Supervisor)",
            **options,
        )
        self._tell(target_reads_story(planned))
        snapshot: TargetSnapshot = await workflow.execute_activity(
            SNAPSHOT_TARGET,
            SnapshotTarget(tenant=run.tenant, run_id=run.run_id, pack=plan.pack, plan=planned.plan),
            result_type=TargetSnapshot,
            summary="Read what exists in the target organization (rule, no AI)",
            **options,
        )
        self._tell(target_snapshot_story(snapshot))
        return snapshot

    # Classify, a decision per conflict and drift, then the answers recorded. An abort during
    # the wait records nothing.
    async def _reconcile(
        self, run: RunInput, plan: DomainPlan, snapshot: TargetSnapshot
    ) -> ReconcileSummary | None:
        if not await self._may_continue():
            return None
        options = _options(run.timeouts)
        projects = tuple(s[PROJECT_SCOPE] for s in run.scopes if PROJECT_SCOPE in s)
        task = ReconcileEntities(tenant=run.tenant, run_id=run.run_id, pack=plan.pack,
                                 snapshot=snapshot.artifact, projects=projects)  # fmt: skip
        summary: ReconcileSummary = await workflow.execute_activity(
            RECONCILE, task, result_type=ReconcileSummary,
            summary="Classify each desired object against the target (rule, no AI)", **options,
        )  # fmt: skip
        self._tell(reconcile_story(summary))
        asked = [(item, reconcile_decision(run, item)) for item in summary.asks]
        for _, decision in asked:
            self._gate.ask(decision)
        if not asked:
            return summary
        ids = [d.id for _, d in asked]
        if not await self._await_answers(run, ids):
            return summary
        self._tell_answers(ids)
        answered = []
        for item, decision in asked:
            given = self._gate.answered("decision", decision.id)
            if given is not None:
                answered.append((item, ReconcileAnswer(entity=item.entity, key=item.key,
                                                       choice=given.choice, by=given.by,
                                                       reason=given.reason)))  # fmt: skip
        record = RecordReconcile(tenant=run.tenant, run_id=run.run_id,
                                 answers=tuple(a for _, a in answered))  # fmt: skip
        await workflow.execute_activity(
            RECORD_RECONCILE, record, summary="Record the answers to the conflicts", **options
        )
        asks = tuple(
            item.model_copy(update={"choice": a.choice, "reason": a.reason, "by": a.by})
            for item, a in answered
        )
        return summary.model_copy(update={"asks": asks})

    async def _org_dag(
        self,
        run: RunInput,
        plan: DomainPlan,
        identities: Sequence[IdentityLink],
        reconciled: ReconcileSummary,
    ) -> OrgDagSummary | None:
        if not await self._may_continue():
            return None
        answers: tuple[SourceAnswer, ...] = ()
        if workflow.patched(SOURCE_OPTIONS_PATCH) and reconciled.source_asks:
            answers = await self._source_answers(run, reconciled.source_asks)
            if not await self._may_continue():
                return None
        projects = tuple(s[PROJECT_SCOPE] for s in run.scopes if PROJECT_SCOPE in s)
        task = BuildOrgDag(tenant=run.tenant, run_id=run.run_id, pack=plan.pack,
                           projects=projects, identities=tuple(identities),
                           source_answers=answers, scoped=self._scoped)  # fmt: skip
        summary: OrgDagSummary = await workflow.execute_activity(
            BUILD_ORG_DAG, task, result_type=OrgDagSummary,
            summary="Order the plan's operations by level and edge (rule, no AI)",
            **_options(run.timeouts),
        )  # fmt: skip
        self._tell(org_dag_story(summary))
        return summary

    # Doc 10 left whole objects to topology and domains; ADR-079 lets a human leave out single
    # objects. The left-out set is saved through the API while this decision waits.
    async def _choose_scope(self, run: RunInput, reconciled: ReconcileSummary) -> bool:
        if not await self._may_continue():
            return False
        asked = scope_decision(run, reconciled)
        self._gate.ask(asked)
        if not await self._await_answers(run, [asked.id]):
            return False
        answer = self._gate.answered("decision", asked.id)
        if answer is None:
            raise ApplicationError(f"{asked.id} settled without an answer", non_retryable=True)
        self._tell_answers([asked.id])
        await self._set_status(run, "discovering")
        return answer.choice == SELECTED

    # One decision per ask; the answered ones go to the DAG, the rest take their default there.
    async def _source_answers(
        self, run: RunInput, asks: Sequence[SourceAsk]
    ) -> tuple[SourceAnswer, ...]:
        asked = [(ask, source_decision(run, ask)) for ask in asks]
        for _, decision in asked:
            self._gate.ask(decision)
        ids = [d.id for _, d in asked]
        self._tell([f"{len(ids)} objects need a choice before they are planned (human)"])
        if not await self._await_answers(run, ids):
            return ()
        self._tell_answers(ids)
        answers = []
        for ask, decision in asked:
            given = self._gate.answered("decision", decision.id)
            if given is not None:
                answers.append(SourceAnswer(entity=ask.entity, key=ask.key, choice=given.choice))
                self._source_choices.append(
                    SourceChoice(target=ask.label, choice=given.choice, by=given.by)
                )
        return tuple(answers)

    async def _waves(
        self,
        run: RunInput,
        plan: DomainPlan,
        identities: Sequence[IdentityLink],
        access: AccessSummary | None,
        mappings: Sequence[DecidedMapping],
    ) -> WavesSummary | None:
        if not await self._may_continue():
            return None
        projects = tuple(s[PROJECT_SCOPE] for s in run.scopes if PROJECT_SCOPE in s)
        task = PlanWaves(tenant=run.tenant, run_id=run.run_id, pack=plan.pack, projects=projects,
                         identities=tuple(identities), access=access,
                         mappings=tuple(mappings))  # fmt: skip
        summary: WavesSummary = await workflow.execute_activity(
            PLAN_WAVES, task, result_type=WavesSummary,
            summary="Lanes, waves and quiet windows (rule, no AI)", **_options(run.timeouts),
        )  # fmt: skip
        self._tell(waves_story(summary))
        return summary

    async def _dry_run(self, run: RunInput, plan: DomainPlan) -> DryRunSummary | None:
        if not await self._may_continue():
            return None
        task = DryRunPlan(tenant=run.tenant, run_id=run.run_id, pack=plan.pack)
        summary: DryRunSummary = await workflow.execute_activity(
            DRY_RUN_PLAN, task, result_type=DryRunSummary,
            summary="Dry run of every write through the gateway (rule, no AI)",
            **_options(run.timeouts),
        )  # fmt: skip
        self._tell(dry_run_story(summary))
        return summary

    async def _decide_domains(self, run: RunInput, plan: DomainPlan) -> DomainPlan:
        if not plan.domains and not plan.proposed:
            return plan
        if not await self._may_continue():
            return plan
        asked = hierarchy_decision(run, plan)
        skips = [(skip, skip_decision(run, skip)) for skip in plan.proposed]
        for decision in (asked, *(d for _, d in skips)):
            self._gate.ask(decision)
        if not await self._await_answers(run, [asked.id, *(d.id for _, d in skips)]):
            return plan
        self._tell_answers([asked.id, *(d.id for _, d in skips)])
        decided = plan.decide(
            use_catalog=self._choice(asked.id) == CATALOG,
            skips={skip.target: d.id for skip, d in skips if self._choice(d.id) == SKIP},
        )
        record = DecidedDomainPlan(tenant=run.tenant, run_id=run.run_id, plan=decided)
        await workflow.execute_activity(RECORD_DOMAIN_PLAN, record, **_options(run.timeouts))
        await self._set_status(run, "discovering")
        return decided

    # Every domain is planned before any is discovered; plans are stored, so each child's own
    # plan step reads its plan back. When the plans hold bulk invocations, their jobs become one
    # manifest and one decision.
    async def _settle_snapshot(self, run: RunInput, plan: DomainPlan) -> SnapshotDecision | None:
        if not await self._may_continue():
            return None
        options = _options(run.timeouts)
        planned = await asyncio.gather(
            *(
                workflow.execute_activity(
                    PLAN_DOMAIN,
                    DiscoverDomainInput(run=run, pack=plan.pack, task=task),
                    result_type=EntityExtractionPlan,
                    summary=f"Domain supervisor (AI) picks extraction modes for {task.domain}",
                    **options,
                )
                for task in plan.domains
            )
        )
        for domain_plan in planned:
            self._tell(domain_story(domain_plan))
        bulk = tuple(i for domain in planned for i in domain.bulk())
        if not bulk:
            return None
        request = SnapshotRequest(
            tenant=run.tenant, run_id=run.run_id, pack=plan.pack, invocations=bulk
        )
        snapshots = await workflow.execute_activity(
            PREPARE_SNAPSHOTS,
            request,
            result_type=SnapshotPlan,
            summary="Prepare the bulk snapshot manifest",
            **options,
        )
        asked = snapshot_decision(run, snapshots)
        self._gate.ask(asked)
        if not await self._await_answers(run, [asked.id]):
            return None
        answer = self._gate.answered("decision", asked.id)
        if answer is None:
            raise ApplicationError(f"{asked.id} settled without an answer", non_retryable=True)
        decision = SnapshotDecision(decision_id=asked.id, approved=False)
        if answer.choice == APPROVE:
            approval = SnapshotApproval(plan=snapshots, approved_by=answer.by)
            await workflow.execute_activity(APPROVE_SNAPSHOTS, approval, **options)
            decision = approval.decision(asked.id)
        self._tell_answers([asked.id])
        self._tell(snapshot_story(decision))
        await self._set_status(run, "discovering")
        return decision

    # The check, then, when it plans any write, the decision on its manifest. Items left for a
    # human are reported and do not stop the run. After the writes the check runs again, so the
    # result shows the target as the writes left it.
    async def _settle_foundation(self, run: RunInput) -> FoundationResult | Abort:
        if not await self._may_continue():
            return self._abort()
        options = _options(run.timeouts)
        report = await workflow.execute_activity(
            CHECK_FOUNDATION,
            run,
            result_type=FoundationReport,
            summary="Check the target foundation (dry run, no AI)",
            **options,
        )
        self._tell(foundation_story(report))
        if report.manifest_hash is None:
            return FoundationResult(report=report)
        asked = foundation_decision(run, report)
        self._gate.ask(asked)
        if not await self._await_answers(run, [asked.id]):
            return self._abort()
        answer = self._gate.answered("decision", asked.id)
        if answer is None:
            raise ApplicationError(f"{asked.id} settled without an answer", non_retryable=True)
        self._tell(answer_story(answer))
        after: FoundationReport | None = None
        if answer.choice == APPLY:
            approval = FoundationApproval(report=report, approved_by=answer.by)
            await workflow.execute_activity(APPLY_FOUNDATION, approval, **options)
            after = await workflow.execute_activity(
                CHECK_FOUNDATION, run, result_type=FoundationReport, **options
            )
        await self._set_status(run, "discovering")
        decision: Literal["apply", "skip"] = "apply" if answer.choice == APPLY else "skip"
        return FoundationResult(report=report, decision=decision, decided_by=answer.by, after=after)

    # The proposal, the topology decision, then one decision per project it names. The decision
    # is recorded and fixes the run's scopes; an abort ends the wait.
    async def _decide_topology(self, run: RunInput) -> tuple[TopologyDecision, RunInput] | Abort:
        if not await self._may_continue():
            return self._abort()
        options = _options(run.timeouts)
        question = await workflow.execute_activity(
            PROPOSE_TOPOLOGY,
            run,
            result_type=TopologyQuestion,
            summary="Topology Agent (AI) reads project facts and proposes the org shape",
            **options,
        )
        self._tell(topology_story(question))
        asked = topology_decision(run, question)
        self._gate.ask(asked)
        if not await self._await_answers(run, [asked.id]):
            return self._abort()
        topology = self._choice(asked.id)
        projects = []
        for exception in question.proposal.exceptions:
            project = question.project(exception.project)
            projects.append((project, project_decision(run, project, exception, topology)))
        for _, decision in projects:
            self._gate.ask(decision)
        if projects and not await self._await_answers(run, [d.id for _, d in projects]):
            return self._abort()
        choices = {project.id: self._choice(decision.id) for project, decision in projects}
        self._tell_answers([asked.id, *(d.id for _, d in projects)])
        decided = TopologyDecision.model_validate(
            {
                "tenant": run.tenant,
                "run_id": run.run_id,
                "topology": topology,
                "excluded": [p for p, _ in projects if choices[p.id] == EXCLUDE],
                "own_org": [p for p, _ in projects if choices[p.id] == OWN_ORG],
            }
        )
        await workflow.execute_activity(RECORD_TOPOLOGY, decided, **options)
        await self._set_status(run, "discovering")
        return decided, run.model_copy(update={"scopes": project_scopes(decided, question)})

    # Called only once a wait has settled, when every decision has its answer or an abort came.
    def _choice(self, decision_id: str) -> str:
        answer = self._gate.answered("decision", decision_id)
        if answer is None:
            raise ApplicationError(f"{decision_id} settled without an answer", non_retryable=True)
        return answer.choice

    def _abort(self) -> Abort:
        aborted = self._gate.aborted
        if aborted is None:
            raise ApplicationError("a wait ended without an abort", non_retryable=True)
        return aborted

    # Each hard stop not accepted up front waits for a decision. A "stop" ends the run; an abort
    # during the wait ends it too, and the caller sees that on the gate.
    async def _settle_constraints(
        self, run: RunInput, providers: ProviderResolution
    ) -> Abort | None:
        asked = [
            constraint_decision(run, constraint)
            for constraint in providers.hard_stops()
            if constraint.id not in run.accepted_constraints
        ]
        if not asked:
            return None
        for decision in asked:
            self._gate.ask(decision)
        if not await self._await_answers(run, [d.id for d in asked]):
            return None
        self._tell_answers([d.id for d in asked])
        for decision in asked:
            answer = self._gate.answered("decision", decision.id)
            if answer is not None and answer.choice == STOP:
                return Abort(reason=f"{decision.evidence[0]} stopped by {answer.by}", by=answer.by)
        await self._set_status(run, "discovering")
        return None

    # Nothing was planned, so the result has no pack and no domains.
    async def _end_before_plan(
        self,
        run: RunInput,
        providers: ProviderResolution | None,
        ended: Abort,
        topology: TopologyDecision | None = None,
    ) -> DiscoveryResult:
        await self._set_status(run, "aborted")
        return DiscoveryResult(
            tenant=run.tenant,
            run_id=run.run_id,
            pack=None,
            plan_source=None,
            plan_reason=None,
            domains=(),
            status="aborted",
            abort_reason=ended.reason,
            answers=self._gate.answers(),
            providers=providers,
            topology=topology,
        )

    async def _discover(
        self,
        run: RunInput,
        plan: DomainPlan,
        tasks: Sequence[DomainTask],
        excluded: Sequence[Exclusion],
        round_: int,
        snapshot: SnapshotDecision | None = None,
    ) -> bool:
        domains = {task.domain for task in tasks}
        parent = workflow.info().workflow_id
        for order in plan.orders():
            batch = [task for task in order if task.domain in domains]
            if not batch:
                continue
            if not await self._may_continue():
                return False
            results = await asyncio.gather(
                *(
                    workflow.execute_child_workflow(
                        DiscoverDomain.run,
                        DiscoverDomainInput(
                            run=run,
                            pack=plan.pack,
                            task=task,
                            excluded=tuple(excluded),
                            snapshot=snapshot,
                        ),
                        id=_child_id(parent, task.domain, round_),
                        static_summary=f"Discover the {task.domain} domain (round {round_})",
                    )
                    for task in batch
                )
            )
            for result in results:
                self._results[result.domain] = result
                self._tell(result_story(result))
        return await self._may_continue()

    # Items raised again in a later round keep their first raising.
    async def _raise_checklist(self, run: RunInput, tasks: Sequence[DomainTask]) -> None:
        new = [
            item
            for task in tasks
            if task.domain in self._results
            for item in self._results[task.domain].checklist
            if item.id not in self._raised
        ]
        if not new:
            return
        for item in new:
            self._raised[item.id] = item
            self._gate.open("checklist", item.id, item.choices)
        options = _options(run.timeouts)
        raised = RaisedChecklist(tenant=run.tenant, run_id=run.run_id, items=tuple(new))
        await workflow.execute_activity(
            RECORD_CHECKLIST,
            raised,
            summary=f"Record {len(new)} checklist items for an operator (no wait)",
            **options,
        )
        reminder = Reminder(
            tenant=run.tenant,
            run_id=run.run_id,
            kind="checklist",
            keys=tuple(item.id for item in new),
            number=1,
        )
        try:
            await workflow.execute_activity(SEND_REMINDER, reminder, result_type=int, **options)
        except ActivityError as failure:
            # The items are recorded; the portal lists them without the reminder.
            workflow.logger.warning(
                "checklist reminder failed run_id=%s cause=%s",
                run.run_id,
                type(failure.cause).__name__,
            )
        self._tell(checklist_story(new))

    # The story is shown as the run's current details in the Temporal UI (ADR-045); it holds no
    # state the run decides on.
    # A str is a Sequence[str] to the type checker; one passed here would add a line per letter.
    def _tell(self, lines: Sequence[str]) -> None:
        if isinstance(lines, str):
            raise TypeError("a story takes a list of lines, not one string")
        self._story += lines
        text = "\n".join(self._story)
        workflow.set_current_details(text[-STORY_LIMIT:])

    def _tell_answers(self, keys: Sequence[str]) -> None:
        for key in keys:
            answer = self._gate.answered("decision", key)
            if answer is not None:
                self._tell(answer_story(answer))

    @workflow.query(name="story")
    def story(self) -> tuple[str, ...]:
        return tuple(self._story)

    # control.runs follows the status, for the control surface (doc 10, 5.4; ADR-038).
    async def _set_status(self, run: RunInput, status: RunStatus) -> None:
        self._status = status
        change = RunStatusChange(tenant=run.tenant, run_id=run.run_id, status=status)
        await workflow.execute_activity(SET_RUN_STATUS, change, **_options(run.timeouts))

    async def _review(
        self,
        run: RunInput,
        plan: DomainPlan,
        dry_run: DryRunSummary,
        waves: WavesSummary | None,
        access: AccessSummary | None,
        mappings: Sequence[DecidedMapping],
    ) -> PlanReviewResult | None:
        if not await self._may_continue():
            return None
        task = ReviewPlan(tenant=run.tenant, run_id=run.run_id, pack=plan.pack,
                          dry_run=dry_run.artifact, waves=waves, access=access,
                          mappings=tuple(mappings), answers=self._gate.answers(),
                          source_choices=tuple(self._source_choices))  # fmt: skip
        review: PlanReviewResult = await workflow.execute_activity(
            REVIEW_PLAN, task, result_type=PlanReviewResult,
            summary="Review the plan: rule findings and the Plan Reviewer (AI)",
            **_options(run.timeouts),
        )  # fmt: skip
        self._tell(review_story(review))
        return review

    # Doc 10, 10.6 (ADR-062): the run asks for approval only once every condition holds. It waits
    # for blocking checklist items, asks each pending rule to be deferred or the plan held, and
    # stops on a critical finding. Returns the deferred rules, or None when the run stopped.
    async def _plan_gate(
        self,
        run: RunInput,
        review: PlanReviewResult | None,
        mappings: Sequence[DecidedMapping],
    ) -> tuple[str, ...] | None:
        if not await self._may_continue():
            return None
        critical = review.critical() if review else ()
        if critical:
            why = f"the plan has critical findings: {', '.join(critical)}"
            self._tell([f"Plan gate (rule): {why}; it must change and be sealed again."])
            self._gate.aborted = Abort(reason=why[:MAX_ABORT_REASON], by=PLAN_GATE)
            return None
        blocking = [i.id for i in self._raised.values()
                    if i.blocking and self._gate.answered("checklist", i.id) is None]  # fmt: skip
        if blocking:
            self._tell([f"Plan gate (rule): waiting for blocking checklist items: "
                        f"{', '.join(blocking)}"])  # fmt: skip
            if not await self._await_answers(run, blocking, kind="checklist"):
                return None
        asked = [(m, pending_rule_decision(run, m)) for m in mappings if m.status == "pending_rule"]
        for _, decision in asked:
            self._gate.ask(decision)
        if asked:
            if not await self._await_answers(run, [d.id for _, d in asked]):
                return None
            self._tell_answers([d.id for _, d in asked])
        held = [m for m, d in asked if self._choice(d.id) == HOLD]
        if held:
            answer = self._gate.answered("decision", pending_rule_decision(run, held[0]).id)
            names = ", ".join(m.proposed.proposal.source_signature for m in held)
            why = f"plan held for pending rules: {names}"[:MAX_ABORT_REASON]
            self._gate.aborted = Abort(reason=why, by=answer.by if answer else PLAN_GATE)
            return None
        deferred = tuple(sorted(m.proposed.proposal.source_signature for m, _ in asked))
        self._tell([f"Plan gate (rule): conditions hold; {len(deferred)} pending rules deferred."])
        return deferred

    async def _seal_and_approve(
        self,
        run: RunInput,
        plan: DomainPlan,
        dry_run: DryRunSummary,
        review: PlanReviewResult | None,
        waves: WavesSummary | None,
        deferred: tuple[str, ...],
        mappings: Sequence[DecidedMapping] = (),
    ) -> tuple[SealedPlan | None, PlanApproval | None]:
        if not await self._may_continue():
            return None, None
        blocking = sum(1 for i in self._raised.values() if i.blocking)
        task = SealPlan(tenant=run.tenant, run_id=run.run_id, pack=plan.pack,
                        dry_run=dry_run.artifact, answers=self._gate.answers(),
                        review_sha256=review.review_sha256 if review else None, waves=waves,
                        checklist_blocking=blocking, deferred=deferred, scoped=self._scoped,
                        library_rules=tuple(sorted({str(r) for m in mappings
                                                    if (r := m.pinned_rule())})))  # fmt: skip
        sealed: SealedPlan = await workflow.execute_activity(
            SEAL_PLAN, task, result_type=SealedPlan,
            summary="Seal the plan manifest and diff it with the last approved plan (rule, no AI)",
            **_options(run.timeouts),
        )  # fmt: skip
        self._tell(seal_story(sealed))
        self._sealed = sealed
        if sealed.manifest_hash is None:
            return sealed, None
        acknowledge = review.must_acknowledge() if review else ()
        self._gate.open_plan(sealed.manifest_hash, sealed.approvals_required, acknowledge)
        if not await self._await_answers(run, [sealed.manifest_hash], kind="plan"):
            return sealed, None
        record = RecordPlanApproval(tenant=run.tenant, run_id=run.run_id,
                                    manifest_hash=sealed.manifest_hash,
                                    approvals_required=sealed.approvals_required,
                                    answers=self._gate.approvals(sealed.manifest_hash))  # fmt: skip
        approval: PlanApproval = await workflow.execute_activity(
            RECORD_PLAN_APPROVAL, record, result_type=PlanApproval,
            summary="Record the plan's approvals", **_options(run.timeouts),
        )  # fmt: skip
        self._tell(approval_story(approval))
        if approval.outcome == "sent_back":
            last = approval.answers[-1]
            why = f"plan sent back: {last.reason}"[:MAX_ABORT_REASON]
            self._gate.aborted = Abort(reason=why, by=last.by)
        return sealed, approval

    async def _may_continue(self) -> bool:
        await workflow.wait_condition(
            lambda: not self._gate.paused or self._gate.aborted is not None
        )
        return self._gate.aborted is None

    # Nothing times out silently: the wait has no end of its own. Each time the durable timer
    # fires, the items still open get a reminder.
    async def _await_answers(
        self, run: RunInput, keys: Sequence[str], kind: RequestKind = "decision"
    ) -> bool:
        def settled() -> bool:
            if self._gate.aborted is not None:
                return True
            return all(self._gate.answered(kind, key) for key in keys)

        await self._set_status(run, "awaiting_decisions")
        number = 0
        while not settled():
            try:
                await workflow.wait_condition(
                    settled, timeout=timedelta(seconds=run.reminder_seconds)
                )
            except TimeoutError:
                number += 1
                await self._remind(run, keys, number, kind)
        return self._gate.aborted is None

    async def _remind(
        self, run: RunInput, keys: Sequence[str], number: int, kind: RequestKind = "decision"
    ) -> None:
        still_open = tuple(k for k in keys if self._gate.answered(kind, k) is None)
        if not still_open:
            return
        reminder = Reminder(
            tenant=run.tenant, run_id=run.run_id, kind=kind, keys=still_open, number=number
        )
        try:
            await workflow.execute_activity(
                SEND_REMINDER, reminder, result_type=int, **_options(run.timeouts)
            )
        except ActivityError as failure:
            # The wait goes on and the next timer sends the next reminder.
            workflow.logger.warning(
                "reminder failed run_id=%s number=%d cause=%s",
                run.run_id,
                number,
                type(failure.cause).__name__,
            )

    @workflow.update(name="approve_plan")
    def approve_plan(self, update: ApprovePlan) -> HumanAnswer:
        return _as_update(
            lambda: self._gate.answer(
                "plan",
                update.manifest_hash,
                update.choice,
                update.approver,
                workflow.now(),
                update.reason,
                update.acknowledged,
            )
        )

    @approve_plan.validator
    def _check_plan(self, update: ApprovePlan) -> None:
        _as_update(lambda: self._gate.check("plan", update.manifest_hash, update.choice,
                                            update.approver, update.reason,
                                            update.acknowledged))  # fmt: skip

    @workflow.update(name="answer_decision")
    def answer_decision(self, update: AnswerDecision) -> HumanAnswer:
        return _as_update(
            lambda: self._gate.answer(
                "decision",
                update.decision_id,
                update.choice,
                update.by,
                workflow.now(),
                update.reason,
            )
        )

    @answer_decision.validator
    def _check_decision(self, update: AnswerDecision) -> None:
        _as_update(
            lambda: self._gate.check(
                "decision", update.decision_id, update.choice, update.by, update.reason
            )
        )

    @workflow.update(name="approve_rule")
    def approve_rule(self, update: ApproveRule) -> HumanAnswer:
        key = f"{update.rule_id}@{update.version}"
        return _as_update(
            lambda: self._gate.answer("rule", key, APPROVE, update.by, workflow.now())
        )

    @approve_rule.validator
    def _check_rule(self, update: ApproveRule) -> None:
        key = f"{update.rule_id}@{update.version}"
        _as_update(lambda: self._gate.check("rule", key, APPROVE, update.by))

    @workflow.update(name="answer_checklist")
    def answer_checklist(self, update: AnswerChecklist) -> HumanAnswer:
        answer = _as_update(
            lambda: self._gate.answer(
                "checklist", update.item_id, update.answer, update.by, workflow.now()
            )
        )
        self._tell(answer_story(answer))
        return answer

    @answer_checklist.validator
    def _check_checklist(self, update: AnswerChecklist) -> None:
        _as_update(lambda: self._gate.check("checklist", update.item_id, update.answer, update.by))

    @workflow.signal(name="pause")
    def pause(self, signal: Pause) -> None:
        if not self._gate.pause(signal.by):
            _ignored("pause")

    @workflow.signal(name="resume")
    def resume(self, signal: Resume) -> None:
        if not self._gate.resume(signal.by):
            _ignored("resume")

    @workflow.signal(name="abort")
    def abort(self, signal: Abort) -> None:
        if not self._gate.abort(signal):
            _ignored("abort")

    @workflow.query(name="progress")
    def progress(self) -> Progress:
        return run_progress(self._status, self._gate, self._domains, self._results.values())

    @workflow.query(name="pending_plan")
    def pending_plan(self) -> PendingPlan | None:
        found = self._gate.pending_plan()
        if found is None:
            return None
        manifest_hash, needed, approved_by, acknowledge = found
        summary = self._sealed.summary if self._sealed else None
        return PendingPlan(manifest_hash=manifest_hash, approvals_required=needed,
                           approved_by=approved_by, acknowledge=acknowledge,
                           summary=summary)  # fmt: skip

    @workflow.query(name="pending_decisions")
    def pending_decisions(self) -> tuple[Decision, ...]:
        return self._gate.pending_decisions()

    @workflow.query(name="pending_checklist")
    def pending_checklist(self) -> tuple[ChecklistItem, ...]:
        return tuple(
            item
            for item in self._raised.values()
            if self._gate.answered("checklist", item.id) is None
        )

    # Levels belong to WF2 (doc 10, Workflow 2); no level runs during discovery.
    @workflow.query(name="current_level")
    def current_level(self) -> int | None:
        return None
