import logging
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from pydantic import BaseModel, JsonValue, ValidationError
from temporalio import activity
from urmp_contracts.access_run import AccessSummary, ComputeAccess, RecordAccess, Widening
from urmp_contracts.bulk import SnapshotApproval, SnapshotPlan
from urmp_contracts.canonical.access import AccessControlEntry, AccessGrant, BypassGrant
from urmp_contracts.canonical.code import Repository
from urmp_contracts.canonical.entity import CanonicalEntity, Principal
from urmp_contracts.canonical.identity import Group, Identity, Membership
from urmp_contracts.checklist import RaisedChecklist
from urmp_contracts.discovery import (
    PROJECT_SCOPE,
    DecidedDomainPlan,
    DiscoverDomainInput,
    DomainPlan,
    EntityExtractionPlan,
    EntityInvocation,
    EntitySetRef,
    RunInput,
    SnapshotRequest,
    entity_set_digest,
    invocation_id,
    record_hash,
)
from urmp_contracts.domains import DomainCatalog, OrgProposal
from urmp_contracts.dry_run import DryRunPlan, DryRunSummary, OpDryRun
from urmp_contracts.envelopes import CallerContext, Role, WouldAction
from urmp_contracts.errors import ConfigError, ManifestMismatchError, describe_validation_error
from urmp_contracts.execution import Compensation, ExecOperation
from urmp_contracts.foundation import FoundationApproval, FoundationReport, FoundationSpec
from urmp_contracts.human import Reminder
from urmp_contracts.identity_map import (
    IdentityLink,
    IdentityProposal,
    RecordIdentities,
    ResolvedIdentities,
    ResolveIdentities,
)
from urmp_contracts.lanes import load_lane_rules
from urmp_contracts.manifests import Manifest, PlanContext
from urmp_contracts.mapping_proposals import (
    DecidedMapping,
    FindUnmapped,
    MappingProposal,
    ProposedMapping,
    ProposeMapping,
    UnmappedFound,
    proposal_problems,
    rule_proposal,
)
from urmp_contracts.mapping_run import MappingContext, MappingIssue, UnmappedItem
from urmp_contracts.modes import ModeProposal
from urmp_contracts.org_dag import BuildOrgDag, OrgDagSummary, PlannedOp
from urmp_contracts.plan_review import PlanReview, PlanReviewResult, ReviewPlan, load_review_rules
from urmp_contracts.plan_seal import PlanApproval, RecordPlanApproval, SealedPlan, SealPlan
from urmp_contracts.providers import AdoRegions, ProviderResolution
from urmp_contracts.reconcile import (
    DECIDED,
    RULESET,
    WEBHOOK,
    ReconcileEntities,
    ReconcileSummary,
    RecordReconcile,
)
from urmp_contracts.rules import EMBED_DIMENSIONS, RuleMatch, RuleNeighbour
from urmp_contracts.runs import RunRecord, RunStatusChange, endpoint_org, pinned_pack
from urmp_contracts.scope import ScopeExclusion
from urmp_contracts.settings import AgentLimits, PlanSettings, RuleSearchSettings
from urmp_contracts.skill_pack import MAPPINGS_DIR, SkillPack
from urmp_contracts.skills import Similarity, Skill, SkillOutput
from urmp_contracts.target_snapshot import (
    PlannedTargetReads,
    PlanTargetReads,
    SnapshotEntry,
    SnapshotTarget,
    TargetEvidence,
    TargetFingerprint,
    TargetReadPlan,
    TargetSnapshot,
)
from urmp_contracts.tools.ado import PipelineRunHours
from urmp_contracts.tools.gateway import GatewayPolicy
from urmp_contracts.topology import (
    TopologyDecision,
    TopologyEvidence,
    TopologyProposal,
    TopologyQuestion,
)
from urmp_contracts.unknowns import (
    FindUnknowns,
    InvestigatedUnknown,
    InvestigateUnknown,
    Unknown,
    UnknownFinding,
    UnknownsFound,
)
from urmp_contracts.waves import PlanFinding, PlanWaves, RepoLane, Wave, WavesSummary, WaveWindow

from urmp_control.agents.context import (
    agent_caller,
    compile_agent_context,
    compile_summary_context,
)
from urmp_control.agents.domain_supervisor import DOMAIN_SUPERVISOR, domain_supervisor_spec
from urmp_control.agents.entity import ENTITY_AGENT, entity_agent_spec
from urmp_control.agents.identity import IDENTITY_AGENT, identity_agent_spec
from urmp_control.agents.investigator import (
    UNKNOWN_INVESTIGATOR,
    gateway_evidence,
    investigator_spec,
)
from urmp_control.agents.mapping import MAPPING_AGENT, mapping_agent_spec
from urmp_control.agents.org_supervisor import org_supervisor_spec
from urmp_control.agents.plan_reviewer import PLAN_REVIEWER, plan_reviewer_spec
from urmp_control.agents.prompts import get_prompt
from urmp_control.agents.target_supervisor import TARGET_SUPERVISOR, target_supervisor_spec
from urmp_control.agents.template import AgentResult, AgentRun, AgentSpec, build_agent_graph
from urmp_control.agents.topology import TOPOLOGY_AGENT, topology_agent_spec
from urmp_control.discovery import (
    ORG_SUPERVISOR,
    Candidate,
    PlanOrigin,
    domain_candidates,
    domain_questions,
    extraction_plan,
    has_choice,
    mode_evidence,
)
from urmp_control.engines.access import COMPILER, Access, compute_access, downgrade, widening
from urmp_control.engines.dag import build_dag
from urmp_control.engines.desired import (
    Desired,
    GitHubMaps,
    Records,
    desired_state,
    policy_lowerings,
)
from urmp_control.engines.execution import exec_operations
from urmp_control.engines.foundation import desired_property
from urmp_control.engines.identity import (
    Ambiguous,
    address,
    facts_of,
    proposed_link,
    repos_of,
    resolve,
)
from urmp_control.engines.mapping.dsl import MapFile, load_map_file
from urmp_control.engines.mapping.engine import MapContext
from urmp_control.engines.plan_gate import plan_summary
from urmp_control.engines.providers import resolve_providers
from urmp_control.engines.reconcile import classify, source_asks
from urmp_control.engines.review import (
    agent_findings,
    merged,
    plan_evidence,
    review_digest,
    rule_findings,
)
from urmp_control.engines.rule_search import EVIDENCE_VERSION, grade, rule_evidence
from urmp_control.engines.seal import plan_diff, seal_plan, sealed_decisions
from urmp_control.engines.snapshot import snapshot_entries, target_candidates
from urmp_control.engines.topology import (
    ProjectReads,
    reads_from_record,
    reads_record,
    summarize,
)
from urmp_control.engines.waves import RepoFacts, assign_waves, lane_of, op_waves, quiet_window
from urmp_control.extraction import Extraction, ToolRefusedError, extract_mapped
from urmp_control.foundation import apply_operation, check_foundation, foundation_caller
from urmp_control.gateway_client import (
    GatewaySessions,
    GatewayToolFailedError,
    GatewayTools,
    list_gateway_tools,
)
from urmp_control.identities import identity_reader, read_target_people
from urmp_control.llm.gateway import LlmGateway
from urmp_control.llm.types import CallContext, JsonObject
from urmp_control.org_plan import domain_coverage, org_evidence, org_plan
from urmp_control.plan_args import ArgsUnavailableError, PlanFacts, plan_args
from urmp_control.plan_dry_run import (
    compensation_tools,
    dry_run_operations,
    operation_tools,
    plan_caller,
)
from urmp_control.probes import probe_caller, probe_counts
from urmp_control.providers import probe_providers, resolver_caller, source_tools
from urmp_control.reads import read_data
from urmp_control.rule_validation import claimed_feature_problem
from urmp_control.snapshot import read_items, snapshot_reader
from urmp_control.snapshots import (
    bulk_caller,
    call_args,
    job_call,
    job_reader,
    snapshot_plan,
    wait_for_job,
)
from urmp_control.storage.artifacts import Artifacts, Rows
from urmp_control.storage.entities import PostgresEntityStore
from urmp_control.storage.execution import PostgresExecutionStore
from urmp_control.storage.notifications import PostgresNotificationStore
from urmp_control.storage.rules import PostgresRuleStore
from urmp_control.storage.runs import PostgresRunStore
from urmp_control.temporal.errors import activity_error, control_error
from urmp_control.topology import gather_evidence, topology_reader
from urmp_control.unknowns import find_unknowns

# The discovery activities (doc 10, 5.1; ADR-035). They are thin: run a plan, an extractor or
# the entity agent, persist the records, and return references and counts. Each runs as the
# entity agent's skill-scoped caller, so the gateway holds even the extractor to the skill's
# read grants.

logger = logging.getLogger(__name__)
# The org plan is one per run, proposed and then decided (ADR-045), and so is the topology
# proposal.
ORG_KEY = "org"
DECIDED_KEY = "org-decided"
# The reconciler's notes kept in the run's result; the rest are in the worker's log count.
MAX_NOTES = 50
GITHUB_MAPS = "canonical__github"
# The Target Supervisor plans one snapshot per run (ADR-055).
TARGET_KEY = "target:snapshot"
REVIEW_KEY = "plan:review"
TOPOLOGY_INVOCATION = "topology"
NO_CHOICE = "the volume rule leaves no invocation more than one mode"


# The rule library the mapping step searches before the Mapping Agent (doc 10, 11.2; ADR-064).
# provider_pair is source->target, as rules name it.
@dataclass(frozen=True, slots=True)
class RuleLibrary:
    store: PostgresRuleStore
    provider_pair: str
    search: RuleSearchSettings = field(default_factory=RuleSearchSettings)


RULE_SEARCH = "rule_search"


@dataclass(frozen=True, slots=True)
class DiscoveryDeps:
    tenant: str
    source_provider: str
    pack: SkillPack
    sessions: GatewaySessions
    llm: LlmGateway
    checkpointer: BaseCheckpointSaver[str]
    entities: PostgresEntityStore
    limits: AgentLimits
    # The run's record and the supervisors' plans (doc 10, 5.4; ADR-038). source and target
    # are provider:org, as the run record names them.
    runs: PostgresRunStore
    source: str
    target: str
    # Provider resolution (doc 10, 6.1; ADR-040): the pack's scale-unit table and whether the
    # profile says the target is EMU.
    regions: AdoRegions
    target_emu: bool
    # The target foundation (doc 10, 6.3; ADR-043): the profile's target, without credentials.
    foundation: FoundationSpec
    # Where bulk jobs leave their rows (doc 10, 7.1; ADR-044).
    artifacts: Artifacts
    # The source's discovery domains, from the pack (doc 10, 7.2; ADR-045).
    domains: DomainCatalog
    rules: RuleLibrary
    # An approved plan's operations as execution runs them (doc 10, 12.1; ADR-067).
    execution: PostgresExecutionStore
    # The org plan's waves and quiet windows (doc 10, 10.2; ADR-058).
    plan: PlanSettings = field(default_factory=PlanSettings)


@dataclass(frozen=True, slots=True)
class _Extracted:
    output: BaseModel
    source: str
    fallback_reason: str | None = None
    prompt_version: str | None = None
    model_alias: str | None = None
    # The extractor's per-record rules and queued items (ADR-051); an agent's output has none.
    rules: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    issues: tuple[MappingIssue, ...] = ()


# Why a found or candidate rule cannot propose for this item: its emit is not a mapping's, or
# the form it emits is not a valid record of the item's type. The agent then proposes, with the
# rule as an example.
def _rule_problem(
    match: RuleMatch, item: UnmappedItem, *, tenant: str, provider: str
) -> str | None:
    try:
        proposal = rule_proposal(match, item)
    except ValidationError as error:
        return f"its emit is not a mapping: {describe_validation_error(error)}"[:500]
    problems = proposal_problems(proposal, item, tenant=tenant, provider=provider)
    return "; ".join(problems)[:500] if problems else None


def _mapped(extraction: Extraction, source: str) -> _Extracted:
    return _Extracted(extraction.output, source, rules=extraction.rules, issues=extraction.issues)


def _records(output: BaseModel) -> list[JsonObject]:
    records = output.records if isinstance(output, SkillOutput) else ()
    return [r.model_dump(mode="json") for r in records if isinstance(r, CanonicalEntity)]


def _records_map(pack: SkillPack, skill: Skill) -> MapFile | None:
    if skill.extractor is None:
        return None
    return load_map_file(pack.root / MAPPINGS_DIR / skill.extractor.records.map)


# How every activity's failure reaches Temporal (doc 10, 5.2; ADR-036): a gateway error by its
# code's policy, anything else by control_error.
@contextmanager
def _reported() -> Iterator[None]:
    try:
        yield
    except (GatewayToolFailedError, ToolRefusedError) as failed:
        raise activity_error(failed.tool_error, activity.info().attempt) from None
    except Exception as error:
        raise control_error(error, activity.info().attempt) from None


# The kinds that create an entity's object: create, or one of its skill's variants (ADR-070).
def _create_kinds(skills: Mapping[str, Skill], entity: str) -> frozenset[str]:
    skill = skills.get(entity)
    ops = skill.front_matter.operations if skill is not None else None
    return ops.create_kinds if ops is not None else frozenset({"create"})


class DiscoveryActivities:
    def __init__(self, deps: DiscoveryDeps) -> None:
        self.deps = deps

    def all(self) -> Sequence[Callable[..., Any]]:
        return (
            self.record_run,
            self.set_run_status,
            self.resolve_providers,
            self.propose_topology,
            self.record_topology,
            self.check_foundation,
            self.apply_foundation,
            self.plan_domains,
            self.record_domain_plan,
            self.record_checklist,
            self.record_mapping_context,
            self.find_unknowns,
            self.investigate_unknown,
            self.find_unmapped,
            self.propose_mapping,
            self.resolve_identities,
            self.record_identities,
            self.compute_access,
            self.record_access,
            self.plan_target_reads,
            self.snapshot_target,
            self.reconcile_entities,
            self.record_reconcile,
            self.build_org_dag,
            self.plan_waves,
            self.dry_run_plan,
            self.review_plan,
            self.seal_plan,
            self.record_plan_approval,
            self.plan_domain,
            self.prepare_snapshots,
            self.approve_snapshots,
            self.extract_entity,
        )

    def _check(self, tenant: str, pack: str | None = None) -> None:
        if tenant != self.deps.tenant:
            raise ConfigError(f"run is for tenant {tenant}; this worker serves {self.deps.tenant}")
        if pack is not None and pack != self.deps.pack.ref:
            raise ConfigError(f"run was planned on {pack}; this worker has {self.deps.pack.ref}")

    # The run pins this worker's skill pack: restarting it on another pack is a conflict.
    @activity.defn(name="record_run")
    async def record_run(self, run: RunInput) -> None:
        with _reported():
            self._check(run.tenant)
            workflow_id = activity.info().workflow_id
            if workflow_id is None:
                raise ConfigError("record_run runs only inside a workflow")
            deps = self.deps
            record = RunRecord(
                tenant=run.tenant,
                run_id=run.run_id,
                source=deps.source,
                target=deps.target,
                skill_pack=pinned_pack(deps.pack.ref, deps.pack.digest),
                started_by=run.started_by,
                workflow_id=workflow_id,
            )
            await deps.runs.start(record)

    @activity.defn(name="set_run_status")
    async def set_run_status(self, change: RunStatusChange) -> None:
        with _reported():
            self._check(change.tenant)
            await self.deps.runs.set_status(change.tenant, change.run_id, change.status)

    # A resolution already stored is returned, so a retry or a restart of the run resolves
    # nothing again.
    @activity.defn(name="resolve_providers")
    async def resolve_providers(self, run: RunInput) -> ProviderResolution:
        with _reported():
            self._check(run.tenant)
            deps = self.deps
            stored = await deps.runs.find_providers(run.tenant, run.run_id)
            if stored is not None:
                return stored
            failure: Exception | None = None
            async with deps.sessions.session(resolver_caller(run.tenant, run.run_id)) as tools:
                try:
                    probes = await probe_providers(tools, endpoint_org(deps.target))
                except Exception as error:
                    failure = error
            # Raised outside the session, whose client would otherwise wrap it.
            if failure is not None:
                raise failure
            resolution = resolve_providers(
                run,
                probes,
                source=deps.source,
                target=deps.target,
                regions=deps.regions,
                target_emu=deps.target_emu,
                needed_tools=source_tools(deps.pack),
            )
            await deps.runs.save_providers(resolution)
            logger.info(
                "providers resolved run_id=%s source=%s target=%s hard_stops=%d",
                run.run_id,
                resolution.source.flavor,
                resolution.target.flavor,
                len(resolution.hard_stops()),
            )
            return resolution

    # The proposal a human decides on (doc 10, 6.2; ADR-041). A stored proposal is returned and
    # stored evidence is not read again, so a retry or a restart asks the same question.
    @activity.defn(name="propose_topology")
    async def propose_topology(self, run: RunInput) -> TopologyQuestion:
        with _reported():
            self._check(run.tenant)
            deps = self.deps
            stored = await deps.runs.find_output(run.tenant, run.run_id, TOPOLOGY_AGENT, ORG_KEY)
            if stored is not None:
                return TopologyQuestion.model_validate(stored)
            evidence = await self._topology_evidence(run)
            question = await self._ask_topology_agent(run, evidence)
            await self._save(run, TOPOLOGY_AGENT, ORG_KEY, question)
            logger.info(
                "topology proposed run_id=%s recommended=%s source=%s exceptions=%d",
                run.run_id,
                question.proposal.recommended,
                question.source,
                len(question.proposal.exceptions),
            )
            return question

    async def _topology_evidence(self, run: RunInput) -> TopologyEvidence:
        deps = self.deps
        stored = await deps.runs.find_topology_evidence(run.tenant, run.run_id)
        if stored is not None:
            return stored
        saved = {
            project: reads_from_record(raw)
            for project, raw in (
                await deps.runs.find_topology_reads(run.tenant, run.run_id)
            ).items()
        }

        async def save(reads: ProjectReads) -> None:
            await deps.runs.save_topology_reads(
                run.tenant, run.run_id, reads.project.id, reads_record(reads)
            )

        failure: Exception | None = None
        async with deps.sessions.session(topology_reader(run.tenant, run.run_id)) as tools:
            try:
                listed, reads = await gather_evidence(tools, saved=saved, save=save)
            except Exception as error:
                failure = error
        # Raised outside the session, whose client would otherwise wrap it.
        if failure is not None:
            raise failure
        evidence = summarize(
            run.tenant, run.run_id, listed, reads, source_org=endpoint_org(deps.source)
        )
        await deps.runs.save_topology_evidence(evidence)
        return evidence

    async def _ask_topology_agent(
        self, run: RunInput, evidence: TopologyEvidence
    ) -> TopologyQuestion:
        result = await self._ask_summary_agent(
            run.tenant,
            run.run_id,
            topology_agent_spec(evidence),
            TopologyProposal,
            TOPOLOGY_INVOCATION,
            evidence,
        )
        if not isinstance(result.output, TopologyProposal):
            raise ConfigError(f"topology agent returned a {type(result.output).__name__}")
        return TopologyQuestion(
            tenant=run.tenant,
            run_id=run.run_id,
            proposal=result.output,
            source=result.source,
            reason=result.fallback_reason,
            projects=tuple(facts.project for facts in evidence.projects),
        )

    # Saved once: a retry saves the same decision, another one is a conflict.
    @activity.defn(name="record_topology")
    async def record_topology(self, decision: TopologyDecision) -> None:
        with _reported():
            self._check(decision.tenant)
            await self.deps.runs.save_topology_decision(decision)
            logger.info(
                "topology decided run_id=%s topology=%s excluded=%d own_org=%d",
                decision.run_id,
                decision.topology,
                len(decision.excluded),
                len(decision.own_org),
            )

    # The target as it is and the writes it needs, planned in dry run; the writes are saved as a
    # manifest, unapproved. The select values come from the projects the run kept in scope.
    @activity.defn(name="check_foundation")
    async def check_foundation(self, run: RunInput) -> FoundationReport:
        with _reported():
            self._check(run.tenant)
            deps = self.deps
            projects = tuple(s[PROJECT_SCOPE] for s in run.scopes if PROJECT_SCOPE in s)
            failure: Exception | None = None
            report: FoundationReport | None = None
            async with deps.sessions.session(foundation_caller(run.tenant, run.run_id)) as tools:
                try:
                    report = await check_foundation(
                        tools, deps.foundation, tenant=run.tenant, run_id=run.run_id,
                        projects=projects,
                    )  # fmt: skip
                except Exception as error:
                    failure = error
            # Raised outside the session, whose client would otherwise wrap it.
            if failure is not None:
                raise failure
            if report is None:
                raise ConfigError("the foundation check returned no report")
            manifest = report.manifest()
            if manifest is not None:
                await deps.runs.save_manifest(manifest)
            logger.info(
                "foundation checked run_id=%s changes=%d open=%d",
                run.run_id,
                len(report.operations),
                len(report.open_items()),
            )
            return report

    # Records the approval, then runs each write under the manifest. A retry approves nothing
    # new, and the gateway returns a write already made instead of sending it again (ADR-016).
    @activity.defn(name="apply_foundation")
    async def apply_foundation(self, approval: FoundationApproval) -> None:
        with _reported():
            report = approval.report
            self._check(report.tenant)
            manifest_hash = report.manifest_hash
            if manifest_hash is None:
                raise ConfigError("a report without operations has nothing to apply")
            deps = self.deps
            await deps.runs.approve_manifest(
                report.tenant, report.run_id, manifest_hash, approval.approved_by
            )
            for operation in report.operations:
                caller = foundation_caller(
                    report.tenant,
                    report.run_id,
                    manifest_hash=manifest_hash,
                    operation_id=operation.operation_id,
                )
                failure: Exception | None = None
                async with deps.sessions.session(caller) as tools:
                    try:
                        await apply_operation(tools, operation)
                    except Exception as error:
                        failure = error
                if failure is not None:
                    raise failure
            logger.info(
                "foundation applied run_id=%s operations=%d", report.run_id, len(report.operations)
            )

    # A plan already stored is returned, so a retry or a later round runs the plan the run
    # started with. The plan is the Org Supervisor's proposal over the domain catalog, judged by
    # its checks, with the skips it proposes left for a human (ADR-045).
    @activity.defn(name="plan_domains")
    async def plan_domains(self, run: RunInput) -> DomainPlan:
        with _reported():
            self._check(run.tenant)
            deps = self.deps
            stored = await deps.runs.find_output(run.tenant, run.run_id, ORG_SUPERVISOR, ORG_KEY)
            if stored is not None:
                return DomainPlan.model_validate(stored)
            coverage = domain_coverage(deps.domains, deps.pack, deps.source_provider)
            topology = await deps.runs.find_topology_evidence(run.tenant, run.run_id)
            decided = await deps.runs.find_topology_decision(run.tenant, run.run_id)
            evidence = org_evidence(run, coverage, topology, decided)
            result = await self._ask_summary_agent(
                run.tenant,
                run.run_id,
                org_supervisor_spec(evidence),
                OrgProposal,
                ORG_KEY,
                evidence,
            )
            if not isinstance(result.output, OrgProposal):
                raise ConfigError(f"org supervisor returned a {type(result.output).__name__}")
            plan = org_plan(
                deps.pack, deps.source_provider, evidence, result.output, _origin(result)
            )
            await self._save(run, ORG_SUPERVISOR, ORG_KEY, plan)
            logger.info(
                "domains planned run_id=%s domains=%d proposed_skips=%d source=%s",
                run.run_id, len(plan.domains), len(plan.proposed), plan.source,
            )  # fmt: skip
            return plan

    # The plan as the human decided it: the hierarchy chosen and the skips answered.
    @activity.defn(name="record_domain_plan")
    async def record_domain_plan(self, decided: DecidedDomainPlan) -> None:
        with _reported():
            self._check(decided.tenant)
            await self._save_key(decided.tenant, decided.run_id, DECIDED_KEY, decided.plan)

    # The run facts map rules read, saved once before discovery (ADR-051).
    @activity.defn(name="record_mapping_context")
    async def record_mapping_context(self, context: MappingContext) -> None:
        with _reported():
            self._check(context.tenant)
            await self.deps.runs.save_mapping_context(context)

    # What the run could not read and a human answers; it goes on without waiting (ADR-049).
    @activity.defn(name="record_checklist")
    async def record_checklist(self, raised: RaisedChecklist) -> None:
        with _reported():
            self._check(raised.tenant)
            await self.deps.runs.save_checklist(raised.tenant, raised.run_id, raised.items)
            logger.info(
                "checklist recorded run_id=%s items=%d blocking=%d",
                raised.run_id, len(raised.items), sum(i.blocking for i in raised.items),
            )  # fmt: skip

    # The unknowns in the run's stored records, by each source skill's rules (ADR-050).
    @activity.defn(name="find_unknowns")
    async def find_unknowns(self, task: FindUnknowns) -> UnknownsFound:
        with _reported():
            deps = self.deps
            self._check(task.tenant, task.pack)
            found: list[Unknown] = []
            for skill in deps.pack.skills.values():
                if skill.front_matter.provider != deps.source_provider:
                    continue
                if not skill.front_matter.unknowns:
                    continue
                records = await deps.entities.find_records(task.tenant, task.run_id, skill.ref)
                found += find_unknowns(skill, records)
            logger.info("unknowns found run_id=%s unknowns=%d", task.run_id, len(found))
            return UnknownsFound(tenant=task.tenant, run_id=task.run_id, unknowns=tuple(found))

    # One investigation per unknown, saved once, so a retry asks the model nothing again.
    @activity.defn(name="investigate_unknown")
    async def investigate_unknown(self, task: InvestigateUnknown) -> InvestigatedUnknown:
        with _reported():
            deps = self.deps
            self._check(task.tenant, task.pack)
            unknown = task.unknown
            stored = await deps.runs.find_output(
                task.tenant, task.run_id, UNKNOWN_INVESTIGATOR, unknown.id
            )
            if stored is not None:
                return InvestigatedUnknown.model_validate(stored)
            skill = deps.pack.skills.get(unknown.skill)
            if skill is None:
                raise ConfigError(f"{deps.pack.ref} has no skill {unknown.skill}")
            result = await self._investigate(task, skill)
            if not isinstance(result.output, UnknownFinding):
                raise ConfigError(f"investigator returned a {type(result.output).__name__}")
            investigated = InvestigatedUnknown(
                unknown=unknown,
                finding=gateway_evidence(result.output),
                source=result.source,
                reason=result.fallback_reason,
            )
            await deps.runs.save_output(
                task.tenant, task.run_id, UNKNOWN_INVESTIGATOR, unknown.id,
                investigated.model_dump(mode="json"),
            )  # fmt: skip
            logger.info(
                "unknown investigated run_id=%s unknown=%s classification=%s source=%s",
                task.run_id, unknown.id, result.output.classification, result.source,
            )  # fmt: skip
            return investigated

    async def _investigate(self, task: InvestigateUnknown, skill: Skill) -> AgentResult:
        deps = self.deps
        prompt = get_prompt(deps.pack, UNKNOWN_INVESTIGATOR)
        caller = agent_caller(prompt, skill, run_id=task.run_id, tenant=task.tenant)

        async def investigate(tools: GatewayTools) -> AgentResult:
            listed = await list_gateway_tools(tools.http, tools.url)
            ctx = compile_agent_context(
                prompt, skill, listed, run_id=task.run_id, tenant=task.tenant,
                output=UnknownFinding,
            )  # fmt: skip
            call = CallContext(
                tenant=task.tenant,
                run_id=task.run_id,
                agent=UNKNOWN_INVESTIGATOR,
                invocation_id=task.unknown.id,
                prompt_version=prompt.version,
            )
            run = AgentRun(ctx=ctx, llm=deps.llm, tools=tools, call=call, limits=deps.limits)
            graph = build_agent_graph(investigator_spec(skill), deps.checkpointer)
            return await graph.run(run, task.unknown.model_dump(mode="json"))

        return await self._gateway(caller, investigate)

    # The mapping queue's unmapped items, for the Mapping Agent (doc 10, 8.2; ADR-052).
    @activity.defn(name="find_unmapped")
    async def find_unmapped(self, task: FindUnmapped) -> UnmappedFound:
        with _reported():
            self._check(task.tenant, task.pack)
            items = await self.deps.entities.find_unmapped(task.tenant, task.run_id)
            logger.info("unmapped found run_id=%s items=%d", task.run_id, len(items))
            refs = tuple(item.ref() for item in items)
            return UnmappedFound(tenant=task.tenant, run_id=task.run_id, items=refs)

    # One proposal per item, saved once; the item then leaves the queue's queued state.
    @activity.defn(name="propose_mapping")
    async def propose_mapping(self, task: ProposeMapping) -> ProposedMapping:
        with _reported():
            deps = self.deps
            self._check(task.tenant, task.pack)
            item = task.item
            stored = await deps.runs.find_output(task.tenant, task.run_id, MAPPING_AGENT, item.id)
            if stored is not None:
                proposed = ProposedMapping.model_validate(stored)
            else:
                proposed = await self._propose(task)
                await deps.runs.save_output(
                    task.tenant, task.run_id, MAPPING_AGENT, item.id,
                    proposed.model_dump(mode="json"),
                )  # fmt: skip
            await deps.entities.mark_proposed(task.tenant, task.run_id, item)
            logger.info(
                "mapping proposed run_id=%s item=%s lowering=%s source=%s",
                task.run_id, item.id, proposed.proposal.lowering, proposed.source,
            )  # fmt: skip
            return proposed

    async def _propose(self, task: ProposeMapping) -> ProposedMapping:
        deps = self.deps
        item = await deps.entities.find_item(task.tenant, task.run_id, task.item)
        if item is None:
            raise ConfigError(f"no unmapped item {task.item.id} in run {task.run_id}")
        source = deps.pack.skills.get(item.skill)
        if source is None:
            raise ConfigError(f"{deps.pack.ref} has no skill {item.skill}")
        # The target skills of the item's domain: what GitHub can carry there.
        targets = [
            skill
            for skill in deps.pack.skills.values()
            if skill.front_matter.similarity is not None
            and skill.front_matter.domain == source.front_matter.domain
        ]
        provider = source.front_matter.provider
        match = await self._search_rules(task, item)
        if match.outcome != "miss":
            problem = _rule_problem(match, item, tenant=task.tenant, provider=provider)
            if problem is None:
                return ProposedMapping(
                    item=task.item, proposal=rule_proposal(match, item), source="rule", rule=match
                )
            match = match.model_copy(update={"set_aside": problem})
        examples = match.examples
        if match.hit is not None:
            examples = (match.hit, *examples)[: max(1, deps.rules.search.max_examples)]
        prompt = get_prompt(deps.pack, MAPPING_AGENT)
        ctx = compile_summary_context(
            prompt, MappingProposal, run_id=task.run_id, tenant=task.tenant, skills=targets
        )
        call = CallContext(
            tenant=task.tenant,
            run_id=task.run_id,
            agent=MAPPING_AGENT,
            invocation_id=item.id,
            prompt_version=prompt.version,
        )
        run = AgentRun(ctx=ctx, llm=deps.llm, tools=_NoTools(), call=call, limits=deps.limits)
        maps, version = self._github_maps(), deps.pack.version

        def lowers(proposal: MappingProposal) -> str | None:
            lowered_to = proposal.github_lowering
            if proposal.proposed_ir is None or lowered_to is None:
                return None
            form = {"entity": item.entity, **proposal.proposed_ir}
            return claimed_feature_problem(
                form, proposal.lowering, lowered_to.ruleset_rule, maps, version
            )

        spec = mapping_agent_spec(
            item, tenant=task.tenant, provider=provider, examples=examples, lowers=lowers
        )
        result = await build_agent_graph(spec, deps.checkpointer).run(
            run, item.model_dump(mode="json")
        )
        if not isinstance(result.output, MappingProposal):
            raise ConfigError(f"mapping agent returned a {type(result.output).__name__}")
        return ProposedMapping(
            item=task.item, proposal=result.output, source=result.source,
            reason=result.fallback_reason, rule=match,
        )  # fmt: skip

    # search_existing_rule (doc 10, 11.2; ADR-064): exact signature first; the embed call only
    # when that misses and the library holds vectors to compare with.
    async def _search_rules(self, task: ProposeMapping, item: UnmappedItem) -> RuleMatch:
        deps, library = self.deps, self.deps.rules
        signature = item.issue.source_signature
        evidence = rule_evidence(item.entity, signature, item.issue.item)
        exact = await library.store.find_by_signature(
            signature, library.provider_pair, task.tenant, "mapping"
        )
        near: list[RuleNeighbour] = []
        model = deps.llm.embed_model
        if not exact and model is not None and await library.store.has_vectors(
            model=model, provider_pair=library.provider_pair, tenant=task.tenant, kind="mapping"
        ):  # fmt: skip
            call = CallContext(
                tenant=task.tenant, run_id=task.run_id, agent=RULE_SEARCH,
                invocation_id=f"rules:{item.id}", prompt_version=EVIDENCE_VERSION,
            )  # fmt: skip
            (vector,) = await deps.llm.embed([evidence], call, EMBED_DIMENSIONS)
            near = await library.store.nearest(
                vector, model=model, provider_pair=library.provider_pair, tenant=task.tenant,
                kind="mapping", limit=library.search.max_examples + 1,
            )  # fmt: skip
        match = grade(evidence, exact, near, library.search)
        logger.info(
            "rule search run_id=%s item=%s outcome=%s examples=%d",
            task.run_id, item.id, match.outcome, len(match.examples),
        )  # fmt: skip
        return match

    # Every source identity's fate on the target, by the resolution ladder (doc 10, 8.3;
    # ADR-053). The rules decide; the Identity Agent proposes only for ambiguous identities.
    @activity.defn(name="resolve_identities")
    async def resolve_identities(self, task: ResolveIdentities) -> ResolvedIdentities:
        with _reported():
            deps = self.deps
            self._check(task.tenant, task.pack)
            found = await deps.entities.find_entity_records(task.tenant, task.run_id, "identity")
            identities = [Identity.model_validate(record) for record in found]
            entries = await deps.entities.find_entity_records(
                task.tenant, task.run_id, "access_control_entry"
            )
            repos = repos_of([AccessControlEntry.model_validate(e) for e in entries])
            previous = await deps.runs.find_identity_links(task.tenant)
            emails = [a for i in identities if (a := address(i)) is not None]
            org = deps.target.partition(":")[2]
            reader = identity_reader(task.tenant, task.run_id)
            people = await self._gateway(
                reader, partial(read_target_people, org=org, emails=emails)
            )
            resolution = resolve(identities, previous, people, repos)
            asked = [await self._propose_identity(task, item) for item in resolution.ambiguous]
            links = sorted((*resolution.links, *asked), key=lambda link: link.identity_id)
            skipped = []
            if not people.saml.available:
                skipped.append("saml: the target organization has no SAML single sign-on")
            if not people.attested.available:
                skipped.append("attested: no attested identities file is configured")
            logger.info(
                "identities resolved run_id=%s identities=%d ambiguous=%d skipped=%d",
                task.run_id, len(links), len(asked), len(skipped),
            )  # fmt: skip
            return ResolvedIdentities(
                tenant=task.tenant, run_id=task.run_id, links=tuple(links),
                members=people.members, skipped=tuple(skipped),
            )  # fmt: skip

    # Saved once per identity, so a retry asks the model nothing again.
    async def _propose_identity(self, task: ResolveIdentities, item: Ambiguous) -> IdentityLink:
        deps = self.deps
        key = item.identity.id
        stored = await deps.runs.find_output(task.tenant, task.run_id, IDENTITY_AGENT, key)
        if stored is None:
            facts = facts_of(item)
            prompt = get_prompt(deps.pack, IDENTITY_AGENT)
            ctx = compile_summary_context(
                prompt, IdentityProposal, run_id=task.run_id, tenant=task.tenant
            )
            call = CallContext(tenant=task.tenant, run_id=task.run_id, agent=IDENTITY_AGENT,
                               invocation_id=key, prompt_version=prompt.version)  # fmt: skip
            run = AgentRun(ctx=ctx, llm=deps.llm, tools=_NoTools(), call=call, limits=deps.limits)
            graph = build_agent_graph(identity_agent_spec(facts), deps.checkpointer)
            result = await graph.run(run, facts.model_dump(mode="json"))
            stored = {"source": result.source, "reason": result.fallback_reason,
                      "proposal": result.output.model_dump(mode="json")}  # fmt: skip
            await deps.runs.save_output(task.tenant, task.run_id, IDENTITY_AGENT, key, stored)
        proposal = IdentityProposal.model_validate(stored["proposal"])
        return proposed_link(item, proposal if stored["source"] == "agent" else None)

    # The settled links go into the tenant's identity map for the next run (ADR-053).
    @activity.defn(name="record_identities")
    async def record_identities(self, recorded: RecordIdentities) -> None:
        with _reported():
            self._check(recorded.tenant)
            await self.deps.runs.save_identity_links(
                recorded.tenant, recorded.run_id, recorded.links
            )

    async def _access(self, tenant: str, run_id: str) -> tuple[Access, dict[str, str]]:
        find = self.deps.entities.find_entity_records
        identities = [Identity.model_validate(r) for r in await find(tenant, run_id, "identity")]
        memberships = [
            Membership.model_validate(r) for r in await find(tenant, run_id, "membership")
        ]
        entries = [
            AccessControlEntry.model_validate(r)
            for r in await find(tenant, run_id, "access_control_entry")
        ]
        repositories = [
            Repository.model_validate(r) for r in await find(tenant, run_id, "repository")
        ]
        groups = [Group.model_validate(r) for r in await find(tenant, run_id, "group")]
        names = {i.id: i.display_name for i in identities}
        names |= {g.id: f"[{g.project}]\\{g.name}" if g.project else g.name for g in groups}
        access = compute_access(tenant, identities, memberships, entries, repositories)
        return access, names

    async def _summary(
        self, tenant: str, run_id: str, access: Access, names: Mapping[str, str]
    ) -> AccessSummary:
        key = f"{tenant}/{run_id}/access/matrix.jsonl.gz"
        matrix = await self.deps.artifacts.write_rows(key, [dict(row) for row in access.matrix])
        repositories = {g.resource.repository for g in access.grants} | {
            r.scope.repository for r in access.rules
        }
        rules = Counter(str(rule.rule.kind) for rule in access.rules)
        found = widening(access)
        return AccessSummary(
            tenant=tenant,
            run_id=run_id,
            identities=len({row["identity"] for row in access.matrix}),
            repositories=len(repositories - {None}),
            grants=len(access.grants),
            flagged=sum(1 for g in access.grants if g.flags),
            bypasses=len(access.bypasses),
            rules=dict(sorted(rules.items())),
            matrix=matrix,
            widening=tuple(
                Widening(
                    principal=Principal.model_validate({"kind": kind, "id": principal}),
                    name=names.get(principal, principal),
                    repositories=tuple(repos),
                )
                for (kind, principal), repos in found.items()
            ),
        )

    # Effective access per identity and repository, and what would widen on GitHub (doc 10,
    # 8.4; ADR-054). Nothing is stored but the matrix, which the same records always rebuild.
    @activity.defn(name="compute_access")
    async def compute_access(self, task: ComputeAccess) -> AccessSummary:
        with _reported():
            self._check(task.tenant, task.pack)
            access, names = await self._access(task.tenant, task.run_id)
            summary = await self._summary(task.tenant, task.run_id, access, names)
            logger.info(
                "access computed run_id=%s grants=%d flagged=%d widening=%d",
                task.run_id, summary.grants, summary.flagged, len(summary.widening),
            )  # fmt: skip
            return summary

    # The derived records with the human's answers applied, one set per canonical type.
    @activity.defn(name="record_access")
    async def record_access(self, task: RecordAccess) -> AccessSummary:
        with _reported():
            self._check(task.tenant, task.pack)
            computed, names = await self._access(task.tenant, task.run_id)
            access = downgrade(computed, task.downgraded)
            sets = (
                ("effective_access", access.effective),
                ("access_grant", access.grants),
                ("bypass_grant", access.bypasses),
                ("policy", access.rules),
            )
            for entity, records in sets:
                scope = {"entity": entity}
                dumped = [record.model_dump(mode="json") for record in records]
                ref = EntitySetRef(
                    tenant=task.tenant,
                    run_id=task.run_id,
                    invocation_id=invocation_id(COMPILER, scope),
                    skill=COMPILER,
                    entity=entity,
                    count=len(dumped),
                    digest=entity_set_digest(record_hash(r) for r in dumped),
                    source="derived",
                )
                await self.deps.entities.save_set(ref, scope, dumped)
            summary = await self._summary(task.tenant, task.run_id, access, names)
            logger.info(
                "access recorded run_id=%s grants=%d rules=%d downgraded=%d",
                task.run_id, summary.grants, len(access.rules), len(task.downgraded),
            )  # fmt: skip
            return summary.model_copy(update={"downgraded": tuple(task.downgraded)})

    # Which target skills the snapshot reads (doc 10, 9.1; ADR-055), saved once per run, so a
    # retry asks the Target Supervisor nothing again.
    @activity.defn(name="plan_target_reads")
    async def plan_target_reads(self, task: PlanTargetReads) -> PlannedTargetReads:
        with _reported():
            deps = self.deps
            self._check(task.tenant, task.pack)
            stored = await deps.runs.find_output(
                task.tenant, task.run_id, TARGET_SUPERVISOR, TARGET_KEY
            )
            if stored is not None:
                return PlannedTargetReads.model_validate(stored)
            counts = await deps.entities.count_entities(task.tenant, task.run_id)
            provider = deps.target.partition(":")[0]
            candidates = target_candidates(deps.pack.skills.values(), counts, provider)
            evidence = TargetEvidence(
                tenant=task.tenant, run_id=task.run_id, candidates=tuple(candidates)
            )
            result = await self._ask_summary_agent(
                task.tenant, task.run_id, target_supervisor_spec(evidence), TargetReadPlan,
                TARGET_KEY, evidence,
            )  # fmt: skip
            if not isinstance(result.output, TargetReadPlan):
                raise ConfigError(f"target supervisor returned a {type(result.output).__name__}")
            origin = _origin(result)
            planned = PlannedTargetReads(
                evidence=evidence, plan=result.output, source=origin.source, reason=origin.reason
            )
            output = planned.model_dump(mode="json")
            await deps.runs.save_output(
                task.tenant, task.run_id, TARGET_SUPERVISOR, TARGET_KEY, output
            )
            logger.info(
                "target reads planned run_id=%s read=%d skipped=%d source=%s",
                task.run_id, sum(p.read for p in result.output.picks),
                sum(not p.read for p in result.output.picks), planned.source,
            )  # fmt: skip
            return planned

    # What exists in the target organization, read by a service principal, keyed and
    # fingerprinted with each skill's similarity. The artifact holds the objects; the table holds
    # each fingerprint with its line, and a retry replaces both.
    @activity.defn(name="snapshot_target")
    async def snapshot_target(self, task: SnapshotTarget) -> TargetSnapshot:
        with _reported():
            deps = self.deps
            self._check(task.tenant, task.pack)
            org = deps.target.partition(":")[2]
            picked = [self._target_skill(p.skill) for p in task.plan.picks if p.read]

            async def read(tools: GatewayTools) -> list[SnapshotEntry]:
                entries: list[SnapshotEntry] = []
                for skill, tool, similarity in picked:
                    items = await read_items(tools, deps.artifacts, tool, org)
                    entity = skill.front_matter.entity
                    entries += snapshot_entries(skill.ref, entity, items, similarity)
                return entries

            entries = await self._gateway(snapshot_reader(task.tenant, task.run_id), read)
            key = f"{task.tenant}/{task.run_id}/target/snapshot.jsonl.gz"
            rows = [entry.model_dump(mode="json") for entry in entries]
            artifact = await deps.artifacts.write_rows(key, rows)
            fingerprints = [
                TargetFingerprint(entity=e.entity, key=e.key, fingerprint=e.fingerprint, line=n)
                for n, e in enumerate(entries)
            ]
            await deps.runs.save_target_fingerprints(task.tenant, task.run_id, fingerprints)
            counts = {skill.front_matter.entity: 0 for skill, _, _ in picked}
            counts |= Counter(entry.entity for entry in entries)
            logger.info(
                "target snapshot run_id=%s objects=%d skills=%d",
                task.run_id, len(entries), len(picked),
            )  # fmt: skip
            return TargetSnapshot(
                tenant=task.tenant,
                run_id=task.run_id,
                artifact=artifact,
                counts=dict(sorted(counts.items())),
                skipped=tuple(p for p in task.plan.picks if not p.read),
            )

    # Doc 10, 9.2's classifier (ADR-056): the desired state from the run's records and the
    # canonical__github maps, against the snapshot; a retry replaces the run's items.
    @activity.defn(name="reconcile_entities")
    async def reconcile_entities(self, task: ReconcileEntities) -> ReconcileSummary:
        with _reported():
            deps = self.deps
            self._check(task.tenant, task.pack)
            desired = await self._desired(task.tenant, task.run_id, task.projects)
            rows = await deps.artifacts.rows(task.snapshot) if task.snapshot else []
            snapshot = [SnapshotEntry.model_validate(row) for row in rows]
            created = await deps.execution.created(task.tenant)
            items = classify(desired.objects, snapshot, self._target_skills(), created)
            await deps.runs.save_reconcile_items(task.tenant, task.run_id, items)
            counts = Counter(str(i.classification) for i in items)
            asks = tuple(i for i in items if i.classification in DECIDED)
            noted = tuple(i for i in items if i.classification in ("equivalent", "orphan"))
            logger.info(
                "reconciled run_id=%s objects=%d asks=%d notes=%d",
                task.run_id, len(items), len(asks), len(desired.notes),
            )  # fmt: skip
            return ReconcileSummary(
                tenant=task.tenant, run_id=task.run_id, counts=dict(sorted(counts.items())),
                asks=asks, noted=noted, notes=tuple(desired.notes[:MAX_NOTES]),
                source_asks=source_asks(desired.objects, items, self._target_skills()),
            )  # fmt: skip

    @activity.defn(name="record_reconcile")
    async def record_reconcile(self, task: RecordReconcile) -> None:
        with _reported():
            self._check(task.tenant)
            await self.deps.runs.answer_reconcile_items(task.tenant, task.run_id, task.answers)

    # Doc 10, 10.1's org DAG (ADR-057): the reconcile items and their answers as operations, by
    # level and edge; a cycle fails the plan. A retry replaces the run's operations.
    @activity.defn(name="build_org_dag")
    async def build_org_dag(self, task: BuildOrgDag) -> OrgDagSummary:
        with _reported():
            deps = self.deps
            self._check(task.tenant, task.pack)
            desired = await self._desired(task.tenant, task.run_id, task.projects)
            items = await deps.runs.find_reconcile_items(task.tenant, task.run_id)
            answers = {(a.entity, a.key): a.choice for a in task.source_answers}
            left_out = await self._left_out(task.tenant, task.run_id, task.scoped)
            dag = build_dag(task.run_id, desired.objects, items, self._target_skills(),
                            task.identities, desired.invite_teams, answers,
                            {(e.entity, e.key) for e in left_out})  # fmt: skip
            key = f"{task.tenant}/{task.run_id}/plan/dag.jsonl.gz"
            rows = [op.model_dump(mode="json") for op in dag.operations]
            artifact = await deps.artifacts.write_rows(key, rows)
            await deps.runs.save_plan_operations(task.tenant, task.run_id, dag.operations)
            levels = Counter(f"L{op.level}" for op in dag.operations)
            logger.info(
                "org dag built run_id=%s operations=%d dropped=%d",
                task.run_id, len(dag.operations), len(dag.dropped),
            )  # fmt: skip
            return OrgDagSummary(
                tenant=task.tenant, run_id=task.run_id, artifact=artifact,
                levels=dict(sorted(levels.items(), key=lambda pair: int(pair[0][1:]))),
                dropped=tuple(dag.dropped),
            )  # fmt: skip

    async def _left_out(self, tenant: str, run_id: str, scoped: bool) -> list[ScopeExclusion]:
        if not scoped:
            return []
        return await self.deps.runs.find_scope_exclusions(tenant, run_id)

    async def _desired(self, tenant: str, run_id: str, projects: Sequence[str]) -> Desired:
        deps = self.deps
        records, ctx, prop = await self._records(tenant, run_id)
        properties = []
        for spec in deps.foundation.custom_properties:
            found, _ = desired_property(deps.foundation.org, spec, projects, None)
            if found is not None:
                properties.append(found)
        return desired_state(records, self._github_maps(), ctx, properties, prop,
                             deps.plan.status_checks)  # fmt: skip

    # The run's canonical records and the map context the canonical__github maps read: the run's
    # facts and the profile's project property.
    async def _records(self, tenant: str, run_id: str) -> tuple[Records, MapContext, str | None]:
        deps = self.deps
        find = deps.entities.find_entity_records
        context = await deps.runs.find_mapping_context(tenant, run_id)
        values = dict(context.values()) if context is not None else {}
        prop = next((p for p in deps.foundation.custom_properties if p.values_from), None)
        facts = values.get("target")
        target: dict[str, JsonValue] = dict(facts) if isinstance(facts, dict) else {}
        if prop is not None:
            target["project_property"] = prop.name
        ctx = MapContext(deps.pack.version, {**values, "target": target})
        records = Records(
            repositories=await find(tenant, run_id, "repository"),
            groups=await find(tenant, run_id, "group"),
            memberships=[Membership.model_validate(r)
                         for r in await find(tenant, run_id, "membership")],
            grants=[AccessGrant.model_validate(r)
                    for r in await find(tenant, run_id, "access_grant")],
            bypasses=[BypassGrant.model_validate(r)
                      for r in await find(tenant, run_id, "bypass_grant")],
            identities=await find(tenant, run_id, "identity"),
            policies=[*await find(tenant, run_id, "policy"),
                      *await find(tenant, run_id, "push_policy")],
            links=tuple((await deps.runs.find_identity_links(tenant)).values()),
            teams=await find(tenant, run_id, "team"),
            work_item_types=await find(tenant, run_id, "work_item_type"),
            service_hooks=await find(tenant, run_id, "service_hook"),
        )  # fmt: skip
        return records, ctx, prop.name if prop else None

    # Doc 10, 10.2 (ADR-058): each planned repository's lane and wave, each operation's wave,
    # and each wave's quiet window from the projects' pipeline runs.
    @activity.defn(name="plan_waves")
    async def plan_waves(self, task: PlanWaves) -> WavesSummary:
        with _reported():
            deps = self.deps
            self._check(task.tenant, task.pack)
            ops = await deps.runs.find_plan_operations(task.tenant, task.run_id)
            repos = await self._repo_facts(task, ops)
            rules = load_lane_rules(deps.pack.root)
            waves, outside = assign_waves(repos, deps.plan.max_repos_per_wave)
            found = op_waves(ops, {r.target: waves[r.key] for r in repos})
            ops = [op.model_copy(update={"wave": found[op.operation_id]}) for op in ops]
            await deps.runs.save_plan_operations(task.tenant, task.run_id, ops)
            projects = sorted({r.project for r in repos} | set(task.projects))
            runs, refused = await self._gateway(windows_reader(task.tenant, task.run_id),
                                                partial(self._runs, projects=projects))  # fmt: skip
            numbers = sorted({0, *waves.values()})
            plan_waves: list[Wave] = []
            findings = [
                PlanFinding(kind="dependency_outside_plan",
                            detail=f"{repo} depends on {dep}, which the plan does not hold")
                for repo, dep in outside
            ]  # fmt: skip
            findings += [
                PlanFinding(kind="runs_unreadable",
                            detail=f"the pipeline runs of {project} could not be read ({code}); "
                                   "its windows leave them out")
                for project, code in sorted(refused.items())
            ]  # fmt: skip
            for number in numbers:
                members = [r for r in repos if waves[r.key] == number]
                scope = sorted({r.project for r in members}) or projects
                window = quiet_window([runs[p] for p in scope if p in runs], deps.plan)
                count = sum(1 for wave in found.values() if wave == number)
                plan_waves.append(Wave(number=number, repositories=tuple(r.key for r in members),
                                       operations=count, window=window))  # fmt: skip
                if window.source == "default":
                    findings.append(PlanFinding(kind="quiet_window_unknown",
                                                detail=_unknown_window(number, scope, window,
                                                                       deps.plan)))  # fmt: skip
            lanes = []
            for repo in repos:
                lane, why = lane_of(repo, rules)
                lanes.append(RepoLane(
                    repository=repo.key, project=repo.project, target=repo.target, lane=lane,
                    why=why, wave=waves[repo.key], native=repo.native, emulated=repo.emulated,
                    gap=repo.gap, pending=repo.pending, decisions=repo.decisions,
                    disabled_source=repo.disabled_source, depends_on=repo.depends_on,
                ))  # fmt: skip
            key = f"{task.tenant}/{task.run_id}/plan/waves.jsonl.gz"
            artifact = await deps.artifacts.write_rows(
                key, [r.model_dump(mode="json") for r in lanes]
            )
            logger.info(
                "waves planned run_id=%s repositories=%d waves=%d findings=%d",
                task.run_id, len(lanes), len(plan_waves), len(findings),
            )  # fmt: skip
            return WavesSummary(tenant=task.tenant, run_id=task.run_id, artifact=artifact,
                                repositories=tuple(lanes), waves=tuple(plan_waves),
                                findings=tuple(findings))  # fmt: skip

    # Doc 10, 10.3 (ADR-059): every planned write sent through the gateway in dry run, in plan
    # order. What would create, update or delete is sealed in a plan manifest, saved unapproved;
    # 10.4's approval of its hash is what lets the gateway run any of it.
    @activity.defn(name="dry_run_plan")
    async def dry_run_plan(self, task: DryRunPlan) -> DryRunSummary:
        with _reported():
            deps = self.deps
            self._check(task.tenant, task.pack)
            ops = await deps.runs.find_plan_operations(task.tenant, task.run_id)
            facts = await self._plan_facts(task.tenant, task.run_id)
            by_kind = operation_tools(self._target_skills())

            async def both(tools: GatewayTools) -> list[OpDryRun]:
                bulk = plan_caller(task.tenant, task.run_id, Role.BULK)
                return await self._gateway(bulk, partial(
                    dry_run_operations, tools, ops, by_kind, facts))  # fmt: skip

            results = await self._gateway(plan_caller(task.tenant, task.run_id), both)
            key = f"{task.tenant}/{task.run_id}/plan/dry_run.jsonl.gz"
            artifact = await deps.artifacts.write_rows(
                key, [r.model_dump(mode="json") for r in results]
            )
            would = Counter(str(r.would) for r in results)
            logger.info(
                "plan dry run run_id=%s operations=%d would=%s",
                task.run_id, len(results), dict(sorted(would.items())),
            )  # fmt: skip
            return DryRunSummary(
                tenant=task.tenant, run_id=task.run_id, operations=len(results),
                would=dict(sorted(would.items())),
                blocked=tuple(r for r in results if r.would is WouldAction.BLOCKED_PRECONDITION),
                conflicts=tuple(r for r in results if r.would is WouldAction.CONFLICT),
                artifact=artifact,
            )  # fmt: skip

    # Doc 10, 10.4 (ADR-060): the dry run's writes sealed with what they were planned under,
    # and the diff against the last approved plan for the same source and target.
    @activity.defn(name="seal_plan")
    async def seal_plan(self, task: SealPlan) -> SealedPlan:
        with _reported():
            deps = self.deps
            self._check(task.tenant, task.pack)
            ops = await deps.runs.find_plan_operations(task.tenant, task.run_id)
            results = [OpDryRun.model_validate(r) for r in await deps.artifacts.rows(task.dry_run)]
            topology = await deps.runs.find_topology_decision(task.tenant, task.run_id)
            left_out = await self._left_out(task.tenant, task.run_id, task.scoped)
            projects = [f"project:{p.name}" for p in topology.excluded] if topology else []
            policy = await self._gateway(
                plan_caller(task.tenant, task.run_id),
                partial(read_data, name=POLICY_TOOL, model=GatewayPolicy,
                        arguments={"org": endpoint_org(deps.target)}),
            )  # fmt: skip
            context = PlanContext(
                source=deps.source, target=deps.target,
                topology=topology.topology if topology else None,
                excluded=tuple(sorted([*projects, *(e.sealed() for e in left_out)])),
                skill_pack=pinned_pack(deps.pack.ref, deps.pack.digest),
                rules=tuple(await deps.entities.find_rules_applied(task.tenant, task.run_id)),
                gateway_version=policy.version, gateway_policy=policy.policy_sha256,
                approvals_required=deps.plan.approvals_required,
                decisions=sealed_decisions(task.answers),
                review_sha256=task.review_sha256,
                deferred=tuple(sorted(task.deferred)) or None,
                library_rules=tuple(sorted(task.library_rules)) or None,
            )  # fmt: skip
            manifest = seal_plan(task.tenant, task.run_id, ops, results, context)
            if manifest is None:
                logger.info("plan sealed run_id=%s operations=0", task.run_id)
                return SealedPlan(tenant=task.tenant, run_id=task.run_id)
            await deps.runs.save_manifest(manifest)
            await deps.execution.save(await self._exec_operations(manifest, ops))
            last = await deps.runs.find_last_approved_plan(task.tenant, deps.source, deps.target,
                                                           task.run_id)  # fmt: skip
            diff = plan_diff(last, manifest)
            summary = plan_summary(
                ops, results, task.waves, task.answers,
                checklist_blocking=task.checklist_blocking, deferred=task.deferred,
                excluded=context.excluded, manifest_hash=manifest.manifest_hash(),
            )  # fmt: skip
            logger.info(
                "plan sealed run_id=%s operations=%d added=%d removed=%d changed=%d",
                task.run_id, len(manifest.operations), len(diff.added), len(diff.removed),
                len(diff.changed),
            )  # fmt: skip
            return SealedPlan(tenant=task.tenant, run_id=task.run_id,
                              manifest_hash=manifest.manifest_hash(),
                              operations=len(manifest.operations),
                              approvals_required=deps.plan.approvals_required,
                              diff=diff, summary=summary)  # fmt: skip

    # What the plan's builders read besides the operation: the target org and the run's
    # repository and identity records.
    async def _plan_facts(self, tenant: str, run_id: str) -> PlanFacts:
        find = self.deps.entities.find_entity_records
        return PlanFacts(
            org=endpoint_org(self.deps.target),
            source_org=endpoint_org(self.deps.source),
            repositories={str(r["id"]): r for r in await find(tenant, run_id, "repository")},
            identities={str(r["id"]): r for r in await find(tenant, run_id, "identity")},
        )

    # Doc 10, 12.1 (ADR-067): each sealed operation's arguments, built again from the run's
    # records and checked against the approved hashes, and the delete that undoes a create.
    async def _exec_operations(
        self, manifest: Manifest, ops: Sequence[PlannedOp]
    ) -> tuple[ExecOperation, ...]:
        facts = await self._plan_facts(manifest.tenant, manifest.run_id)
        skills = self._target_skills()
        undo = compensation_tools(skills)
        planned = {op.operation_id: op for op in ops}
        args, compensations = {}, {}
        for sealed in manifest.operations:
            op = planned[sealed.operation_id]
            try:
                args[op.operation_id] = plan_args(sealed.tool, op, facts).model_dump(mode="json")
                tool = undo.get(op.entity) if op.kind in _create_kinds(skills, op.entity) else None
                if tool is not None:
                    built = plan_args(tool, op, facts).model_dump(mode="json")
                    compensations[op.operation_id] = Compensation(tool=tool, args=built)
            except ArgsUnavailableError as error:
                raise ManifestMismatchError(f"{op.operation_id}: {error}") from None
        return exec_operations(manifest, args, compensations)

    # Doc 10, 10.5 (ADR-061): the evidence an approver should look at, the pack's review rules
    # findings, and what the Plan Reviewer adds. Saved once, so a retry asks nothing again.
    @activity.defn(name="review_plan")
    async def review_plan(self, task: ReviewPlan) -> PlanReviewResult:
        with _reported():
            deps = self.deps
            self._check(task.tenant, task.pack)
            stored = await deps.runs.find_output(
                task.tenant, task.run_id, PLAN_REVIEWER, REVIEW_KEY
            )
            if stored is not None:
                return PlanReviewResult.model_validate(stored)
            results = [OpDryRun.model_validate(r) for r in await deps.artifacts.rows(task.dry_run)]
            evidence = plan_evidence(task.tenant, task.run_id, results, task.waves, task.access,
                                     task.mappings, task.answers,
                                     await self._library_rules(task.mappings),
                                     task.source_choices)  # fmt: skip
            rules = rule_findings(evidence, load_review_rules(deps.pack.root))
            asked = await self._ask_summary_agent(
                task.tenant, task.run_id, plan_reviewer_spec(evidence), PlanReview, REVIEW_KEY,
                evidence,
            )  # fmt: skip
            if not isinstance(asked.output, PlanReview):
                raise ConfigError(f"plan reviewer returned a {type(asked.output).__name__}")
            findings = merged(rules, agent_findings(asked.output))
            key = f"{task.tenant}/{task.run_id}/plan/review_evidence.jsonl.gz"
            artifact = await deps.artifacts.write_rows(
                key, [i.model_dump(mode="json") for i in evidence.items]
            )
            origin = _origin(asked)
            review = PlanReviewResult(
                tenant=task.tenant, run_id=task.run_id, findings=findings, source=origin.source,
                reason=origin.reason, review_sha256=review_digest(findings), evidence=artifact,
            )  # fmt: skip
            await deps.runs.save_output(task.tenant, task.run_id, PLAN_REVIEWER, REVIEW_KEY,
                                        review.model_dump(mode="json"))  # fmt: skip
            logger.info(
                "plan reviewed run_id=%s evidence=%d rule_findings=%d agent_findings=%d source=%s",
                task.run_id, len(evidence.items), len(rules), len(findings) - len(rules),
                review.source,
            )  # fmt: skip
            return review

    # Each approver's answer, kept; the manifest is approved for the gateway once enough
    # distinct approvers approved (ADR-060).
    @activity.defn(name="record_plan_approval")
    async def record_plan_approval(self, task: RecordPlanApproval) -> PlanApproval:
        with _reported():
            self._check(task.tenant)
            approval = await self.deps.runs.record_plan_approval(task)
            logger.info("plan %s run_id=%s approvals=%d", approval.outcome, task.run_id,
                        len(task.answers))  # fmt: skip
            return approval

    # A quiet window is advice, not migration input: a project whose runs the gateway refuses
    # is left out of the windows, with the code; a retryable error retries the activity.
    async def _runs(
        self, tools: GatewayTools, projects: Sequence[str]
    ) -> tuple[dict[str, PipelineRunHours], dict[str, str]]:
        since = (datetime.now(UTC) - timedelta(days=self.deps.plan.analytics_days)).date()
        found: dict[str, PipelineRunHours] = {}
        refused: dict[str, str] = {}
        for project in projects:
            args: JsonObject = {"project": project, "since": since.isoformat()}
            try:
                found[project] = await read_data(tools, RUNS_TOOL, args, PipelineRunHours)
            except ToolRefusedError as error:
                refused[project] = str(error.tool_error.code)
        return found, refused

    async def _repo_facts(self, task: PlanWaves, ops: Sequence[PlannedOp]) -> list[RepoFacts]:
        records, ctx, _ = await self._records(task.tenant, task.run_id)
        by_id = {str(r["id"]): r for r in records.repositories}
        planned: dict[str, str] = {}
        for op in ops:
            objects = {*_create_kinds(self._target_skills(), REPO_ENTITY), "update"}
            if op.entity == REPO_ENTITY and op.kind in objects:
                for source in op.sources:
                    if source in by_id:
                        record = by_id[source]
                        planned[f"{record['project']}/{record['name']}"] = op.target
        target_key = {target: key for key, target in planned.items()}
        counts: dict[str, Counter[str]] = {key: Counter() for key in planned}
        for key, lowering in policy_lowerings(records, self._github_maps(), ctx):
            if key in counts:
                counts[key][lowering] += 1
        for mapping in task.mappings:
            if mapping.status != "pending_rule":
                continue
            for key in _scoped(mapping.proposed.proposal.proposed_ir, planned):
                counts[key]["pending"] += 1
        decided: dict[str, set[str]] = {key: set() for key in planned}
        for op in ops:
            repository = op.target if op.entity == REPO_ENTITY else op.item.get("repository")
            owner = target_key.get(str(repository))
            if op.decision is not None and owner is not None:
                decided[owner].add(op.decision)
        for widened in task.access.widening if task.access else ():
            for key in widened.repositories:
                if key in decided:
                    decided[key].add(f"access:{widened.principal.id}")
        by_name = {key.split("/", 1)[1]: key for key in planned}
        for link in task.identities:
            if link.target.outside_collaborator:
                for name in link.target.repos:
                    if name in by_name:
                        decided[by_name[name]].add(f"identity:{link.identity_id}")
        depends = await self._dependencies(task.tenant, task.run_id)
        facts = []
        for key in sorted(planned):
            record = next(r for r in records.repositories
                          if f"{r['project']}/{r['name']}" == key)  # fmt: skip
            c = counts[key]
            facts.append(RepoFacts(
                key=key, project=str(record["project"]), target=planned[key],
                native=c["native"], emulated=c["emulated"], gap=c["gap"], pending=c["pending"],
                decisions=len(decided[key]), disabled_source=bool(record.get("is_disabled")),
                depends_on=tuple(sorted(depends.get(key, ()))),
            ))  # fmt: skip
        return facts

    # Submodules from the topology reads (doc 10, 6.2): a repository depends on each ADO
    # repository it embeds.
    async def _dependencies(self, tenant: str, run_id: str) -> dict[str, set[str]]:
        found: dict[str, set[str]] = defaultdict(set)
        for raw in (await self.deps.runs.find_topology_reads(tenant, run_id)).values():
            reads = reads_from_record(dict(raw))
            for repository, read in reads.submodules:
                for module in read.value.items if read.value else ():
                    if module.project and module.repository:
                        key = f"{reads.project.name}/{repository}"
                        found[key].add(f"{module.project}/{module.repository}")
        return found

    def _github_maps(self) -> GitHubMaps:
        folder = {p.name: p for p in self.deps.pack.map_files if p.parent.name == GITHUB_MAPS}
        names = ("repository", "group", "policy", "issue-type")
        missing = sorted({f"{n}.map.yaml" for n in names} - set(folder))
        if missing:
            raise ConfigError(f"the pack has no {', '.join(missing)} in {GITHUB_MAPS}")
        targets = self._target_skills()
        ruleset, webhook = targets.get(RULESET), targets.get(WEBHOOK)
        return GitHubMaps(
            repository=load_map_file(folder["repository.map.yaml"]),
            group=load_map_file(folder["group.map.yaml"]),
            policy=load_map_file(folder["policy.map.yaml"]),
            issue_type=load_map_file(folder["issue-type.map.yaml"]),
            rule_parameters=ruleset.front_matter.rule_parameters if ruleset else {},
            webhook_events=webhook.front_matter.event_map if webhook else {},
        )

    def _target_skills(self) -> dict[str, Skill]:
        provider = self.deps.target.partition(":")[0]
        return {
            s.front_matter.entity: s
            for s in self.deps.pack.skills.values()
            if s.front_matter.provider == provider and s.front_matter.similarity is not None
        }

    def _target_skill(self, ref: str) -> tuple[Skill, str, Similarity]:
        skill = self.deps.pack.skills.get(ref)
        if skill is None or skill.front_matter.similarity is None or skill.tools is None:
            raise ConfigError(f"{ref} is not a target skill of the pack")
        (grant,) = skill.tools.read
        return skill, grant.name, skill.front_matter.similarity

    @activity.defn(name="plan_domain")
    async def plan_domain(self, task: DiscoverDomainInput) -> EntityExtractionPlan:
        with _reported():
            run = task.run
            self._check(run.tenant, task.pack)
            domain = task.task.domain
            stored = await self.deps.runs.find_output(
                run.tenant, run.run_id, DOMAIN_SUPERVISOR, domain
            )
            if stored is not None:
                return EntityExtractionPlan.model_validate(stored)
            pack = self.deps.pack
            candidates, skipped = domain_candidates(pack, task.task, run)
            counts = await self._probe(run, candidates)
            choosing = [c for c in candidates if has_choice(c, counts.get(c.invocation_id))]
            proposal: ModeProposal | None = None
            origin = PlanOrigin("fallback", NO_CHOICE)
            if choosing:
                evidence = mode_evidence(run, domain, choosing, counts)
                result = await self._ask_summary_agent(
                    run.tenant, run.run_id, domain_supervisor_spec(evidence), ModeProposal,
                    f"domain:{domain}", evidence,
                )  # fmt: skip
                if not isinstance(result.output, ModeProposal):
                    raise ConfigError(
                        f"domain supervisor returned a {type(result.output).__name__}"
                    )
                proposal, origin = result.output, _origin(result)
            plan = extraction_plan(
                pack, run, domain, (candidates, skipped), counts, proposal, origin,
                domain_questions(pack, task.task),
            )  # fmt: skip
            await self._save(run, DOMAIN_SUPERVISOR, domain, plan)
            logger.info(
                "domain planned run_id=%s domain=%s invocations=%d bulk=%d overridden=%d "
                "source=%s",
                run.run_id, domain, len(plan.invocations),
                sum(1 for i in plan.invocations if i.mode == "bulk"),
                sum(1 for i in plan.invocations if i.mode_source == "rule"), plan.source,
            )  # fmt: skip
            return plan

    async def _probe(self, run: RunInput, candidates: Sequence[Candidate]) -> dict[str, int | None]:
        if not any(c.skill.front_matter.volume for c in candidates):
            return {}
        failure: Exception | None = None
        counts: dict[str, int | None] = {}
        async with self.deps.sessions.session(probe_caller(run.tenant, run.run_id)) as tools:
            try:
                counts = await probe_counts(tools, candidates)
            except Exception as error:
                failure = error
        # Raised outside the session, whose client would otherwise wrap it.
        if failure is not None:
            raise failure
        return counts

    # An agent with no tools that answers from a summary, on one thread per run and invocation.
    # The library rules the plan uses, as they stand now: a rule deprecated or withdrawn since
    # the run found it is a finding (ADR-066).
    async def _library_rules(
        self, mappings: Sequence[DecidedMapping]
    ) -> list[tuple[str, str, str | None]]:
        found: list[tuple[str, str, str | None]] = []
        for ref in sorted({r for m in mappings if (r := m.pinned_rule())}, key=str):
            stored = await self.deps.rules.store.get(ref)
            status = stored.status if stored is not None else "missing"
            successor = stored.deprecated_by if stored is not None else None
            found.append((str(ref), status, str(successor) if successor else None))
        return found

    async def _ask_summary_agent(
        self,
        tenant: str,
        run_id: str,
        spec: AgentSpec,
        output: type[BaseModel],
        invocation: str,
        evidence: BaseModel,
    ) -> AgentResult:
        deps = self.deps
        prompt = get_prompt(deps.pack, spec.agent)
        ctx = compile_summary_context(prompt, output, run_id=run_id, tenant=tenant)
        call = CallContext(
            tenant=tenant,
            run_id=run_id,
            agent=spec.agent,
            invocation_id=invocation,
            prompt_version=prompt.version,
        )
        agent = AgentRun(ctx=ctx, llm=deps.llm, tools=_NoTools(), call=call, limits=deps.limits)
        graph = build_agent_graph(spec, deps.checkpointer)
        return await graph.run(agent, evidence.model_dump(mode="json"))

    # The run's bulk jobs as one manifest, saved unapproved (ADR-044). The same plans give the
    # same manifest, so a retry saves nothing new.
    @activity.defn(name="prepare_snapshots")
    async def prepare_snapshots(self, request: SnapshotRequest) -> SnapshotPlan:
        with _reported():
            self._check(request.tenant, request.pack)
            plan = snapshot_plan(self.deps.pack, request)
            await self.deps.runs.save_manifest(plan.manifest())
            logger.info(
                "snapshots prepared run_id=%s operations=%d", request.run_id, len(plan.operations)
            )
            return plan

    @activity.defn(name="approve_snapshots")
    async def approve_snapshots(self, approval: SnapshotApproval) -> None:
        with _reported():
            plan = approval.plan
            self._check(plan.tenant)
            await self.deps.runs.approve_manifest(
                plan.tenant, plan.run_id, plan.manifest_hash, approval.approved_by
            )

    async def _save(self, run: RunInput, agent: str, key: str, plan: BaseModel) -> None:
        output = plan.model_dump(mode="json")
        await self.deps.runs.save_output(run.tenant, run.run_id, agent, key, output)

    async def _save_key(self, tenant: str, run_id: str, key: str, plan: BaseModel) -> None:
        output = plan.model_dump(mode="json")
        await self.deps.runs.save_output(tenant, run_id, ORG_SUPERVISOR, key, output)

    @activity.defn(name="extract_entity")
    async def extract_entity(self, invocation: EntityInvocation) -> EntitySetRef:
        with _reported():
            return await self._extract_entity(invocation)

    async def _extract_entity(self, invocation: EntityInvocation) -> EntitySetRef:
        deps = self.deps
        self._check(invocation.tenant, invocation.pack)
        # A retry after the records were saved returns them and reads nothing again.
        stored = await deps.entities.find_set(
            invocation.tenant, invocation.run_id, invocation.invocation_id
        )
        if stored is not None:
            return stored
        skill = deps.pack.skills.get(invocation.skill)
        if skill is None or skill.front_matter.canonical is None:
            raise ConfigError(f"{deps.pack.ref} has no source skill {invocation.skill}")
        prompt = get_prompt(deps.pack, ENTITY_AGENT)
        caller = agent_caller(prompt, skill, run_id=invocation.run_id, tenant=invocation.tenant)
        failure: Exception | None = None
        async with deps.sessions.session(caller) as tools:
            try:
                extracted = await self._run(invocation, skill, tools)
            except Exception as error:
                failure = error
        # Raised outside the session, whose client would otherwise wrap it.
        if failure is not None:
            raise failure
        records = _records(extracted.output)
        ref = EntitySetRef.model_validate(
            {
                "tenant": invocation.tenant,
                "run_id": invocation.run_id,
                "invocation_id": invocation.invocation_id,
                "skill": skill.ref,
                "entity": skill.front_matter.canonical,
                "count": len(records),
                "digest": entity_set_digest(record_hash(r) for r in records),
                "source": extracted.source,
                "fallback_reason": extracted.fallback_reason,
                "prompt_version": extracted.prompt_version,
                "model_alias": extracted.model_alias,
                "unmapped": sum(i.kind == "unmapped" for i in extracted.issues),
                "mapping_failed": sum(i.kind == "mapping_failed" for i in extracted.issues),
            }
        )
        await deps.entities.save_set(
            ref, invocation.scope, records, rules=extracted.rules, issues=extracted.issues
        )
        return ref

    async def _run(
        self, invocation: EntityInvocation, skill: Skill, tools: GatewayTools
    ) -> _Extracted:
        deps = self.deps
        map_file = _records_map(deps.pack, skill)
        scope: dict[str, str] = dict(invocation.scope)
        task: JsonObject = {"skill": skill.ref, "scope": dict(scope)}
        if invocation.mode == "bulk":
            if map_file is None:
                raise ConfigError(f"{skill.ref} has no extractor for bulk mode")
            prefetched = await self._snapshots(invocation, skill)
            context = await self._mapping_context(invocation)
            extraction = await extract_mapped(
                skill, map_file, scope, tools, tenant=invocation.tenant,
                pack_version=deps.pack.version, prefetched=prefetched, context=context,
            )  # fmt: skip
            return _mapped(extraction, "bulk")
        if invocation.mode == "deterministic":
            if map_file is None:
                raise ConfigError(f"{skill.ref} has no extractor for deterministic mode")
            context = await self._mapping_context(invocation)
            extraction = await extract_mapped(
                skill, map_file, scope, tools, tenant=invocation.tenant,
                pack_version=deps.pack.version, context=context,
            )  # fmt: skip
            return _mapped(extraction, "extractor")
        prompt = get_prompt(deps.pack, ENTITY_AGENT)
        listed = await list_gateway_tools(tools.http, tools.url)
        ctx = compile_agent_context(
            prompt, skill, listed, run_id=invocation.run_id, tenant=invocation.tenant
        )
        spec = entity_agent_spec(
            skill, map_file, tenant=invocation.tenant, pack_version=deps.pack.version
        )
        call = CallContext(
            tenant=invocation.tenant,
            run_id=invocation.run_id,
            agent=ENTITY_AGENT,
            invocation_id=invocation.invocation_id,
            prompt_version=prompt.version,
        )
        run = AgentRun(ctx=ctx, llm=deps.llm, tools=tools, call=call, limits=deps.limits)
        result = await build_agent_graph(spec, deps.checkpointer).run(run, task)
        return _Extracted(
            result.output,
            result.source,
            result.fallback_reason,
            result.prompt_version,
            result.model_alias,
        )

    # The run facts a map's `when` reads (ADR-051); none for a run that saved none.
    async def _mapping_context(self, invocation: EntityInvocation) -> dict[str, JsonValue]:
        saved = await self.deps.runs.find_mapping_context(invocation.tenant, invocation.run_id)
        return saved.values() if saved is not None else {}

    # Each bulk call starts its approved job, waits for it and reads its rows. A retry finds the
    # job it started: the gateway returns the stored start, and the job keeps its id.
    async def _snapshots(self, invocation: EntityInvocation, skill: Skill) -> dict[str, Rows]:
        grant = invocation.snapshot
        if grant is None or skill.extractor is None:
            raise ConfigError(f"{invocation.invocation_id} runs in bulk without a snapshot grant")
        rows: dict[str, Rows] = {}
        for call in skill.extractor.calls:
            bulk = call.bulk
            if bulk is None:
                continue
            operation = grant.operations.get(call.id)
            if operation is None:
                raise ConfigError(
                    f"{invocation.invocation_id}: no approved operation for {call.id}"
                )
            args = call_args(call, dict(invocation.scope))
            starter = bulk_caller(
                invocation.tenant, invocation.run_id, grant.manifest_hash, operation
            )
            await self._gateway(starter, partial(job_call, tool=bulk, args=args))
            reader = job_reader(invocation.tenant, invocation.run_id)
            waiting = partial(wait_for_job, tool=bulk, args=args, beat=activity.heartbeat)
            job = await self._gateway(reader, waiting)
            if job.error is not None:
                raise ToolRefusedError(bulk, job.error)
            if job.artifact is None:
                raise ConfigError(f"{bulk} job {job.job_id} ended without an artifact")
            rows[call.id] = await self.deps.artifacts.rows(job.artifact)
            logger.info(
                "snapshot read invocation_id=%s call=%s job_id=%s rows=%d",
                invocation.invocation_id, call.id, job.job_id, len(rows[call.id]),
            )  # fmt: skip
        return rows

    async def _gateway[T](
        self, caller: CallerContext, step: Callable[[GatewayTools], Awaitable[T]]
    ) -> T:
        failure: Exception | None = None
        result: T | None = None
        async with self.deps.sessions.session(caller) as tools:
            try:
                result = await step(tools)
            except Exception as error:
                failure = error
        # Raised outside the session, whose client would otherwise wrap it.
        if failure is not None:
            raise failure
        if result is None:
            raise ConfigError("a gateway step returned nothing")
        return result


# The plan's pipeline-run reads (doc 10, 10.2; ADR-058), by a service principal.
WINDOWS_READER = "service:plan-windows"
RUNS_TOOL = "ado.analytics.pipeline_runs"
# The gateway's own policy, pinned into the plan manifest (ADR-060).
POLICY_TOOL = "gateway.policy.get"
REPO_ENTITY = "code.repo"


def windows_reader(tenant: str, run_id: str) -> CallerContext:
    return CallerContext(run_id=run_id, tenant=tenant, principal=WINDOWS_READER, role=Role.READ)


# The planned repositories a proposed rule reaches: its repository, or each of its project.
def _scoped(ir: Mapping[str, JsonValue] | None, planned: Mapping[str, str]) -> list[str]:
    scope = ir.get("scope") if ir else None
    if not isinstance(scope, dict):
        return []
    project, repository = scope.get("project"), scope.get("repository")
    if repository:
        key = f"{project}/{repository}"
        return [key] if key in planned else []
    return [key for key in planned if key.split("/", 1)[0] == project]


def _unknown_window(number: int, projects: Sequence[str], window: WaveWindow,
                    plan: PlanSettings) -> str:  # fmt: skip
    return (
        f"wave {number}: {window.runs} pipeline runs in the last {plan.analytics_days} days for "
        f"{', '.join(projects)}, fewer than {plan.min_runs}; the default window {window.weekday} "
        f"{window.start} for {window.hours} hours ({window.timezone}) applies"
    )


def _origin(result: AgentResult) -> PlanOrigin:
    if result.source == "agent":
        return PlanOrigin("agent")
    return PlanOrigin("fallback", result.fallback_reason)


# The Topology Agent and the domain supervisor hold no gateway tools; their context offers only
# the submission.
class _NoTools:
    async def call(self, name: str, arguments: JsonObject) -> JsonObject:
        raise ConfigError(f"a summary agent holds no tools, yet called {name}")


# Reminders for requests still open when a workflow's durable timer fires (doc 10, 5.3;
# ADR-037). They go to the outbox; the portal and any mail sender deliver them.
class HumanActivities:
    def __init__(self, tenant: str, notifications: PostgresNotificationStore) -> None:
        self.tenant = tenant
        self.notifications = notifications

    def all(self) -> Sequence[Callable[..., Any]]:
        return (self.send_reminder,)

    @activity.defn(name="send_reminder")
    async def send_reminder(self, reminder: Reminder) -> int:
        with _reported():
            if reminder.tenant != self.tenant:
                raise ConfigError(
                    f"reminder is for tenant {reminder.tenant}; this worker serves {self.tenant}"
                )
            added = await self.notifications.add(reminder)
            logger.info(
                "reminder queued run_id=%s kind=%s items=%d number=%d",
                reminder.run_id,
                reminder.kind,
                len(reminder.keys),
                reminder.number,
            )
            return added
