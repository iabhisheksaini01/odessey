from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from pydantic import ValidationError
from temporalio.client import Client, WorkflowExecutionStatus, WorkflowHandle
from temporalio.service import RPCError, RPCStatusCode
from urmp_contracts.catalog import Catalog
from urmp_contracts.checklist import ChecklistItem
from urmp_contracts.discovery import DiscoveryResult
from urmp_contracts.errors import ConfigError, describe_validation_error
from urmp_contracts.execution import ExecOperation, RollbackReport
from urmp_contracts.human import (
    AnswerChecklist,
    AnswerDecision,
    ApprovePlan,
    Decision,
    HumanAnswer,
    Progress,
)
from urmp_contracts.manifests import Manifest
from urmp_contracts.plan_seal import PendingPlan
from urmp_contracts.reconcile import ReconcileItem, reconcile_decision_id
from urmp_contracts.scope import SCOPE_DECISION, ScopeExclusion
from urmp_contracts.settings import Settings
from urmp_contracts.skill_pack import load_skill_pack
from urmp_contracts.skills import Skill

from urmp_control.temporal.execution_workflow import ExecuteLevels, RollbackExecution
from urmp_control.temporal.worker import (
    connect_temporal,
    discovery_handle,
    discovery_run_input,
    execution_handle,
    start_discovery,
    start_execution,
    start_rollback,
)
from urmp_control.temporal.workflows import DiscoverPlanOrg

EXECUTION_DECISION = "dec:exec:"
RECONCILE = "dec:reconcile:"
SOURCE = "dec:source:"


@dataclass(frozen=True, slots=True)
class RunState:
    status: str
    progress: Progress | None
    story: tuple[str, ...]
    result: DiscoveryResult | None


@dataclass(frozen=True, slots=True)
class ScopeView:
    open: bool
    items: tuple[ReconcileItem, ...]
    left_out: tuple[ScopeExclusion, ...]


class ScopeStore(Protocol):
    async def find_reconcile_items(self, tenant: str, run_id: str) -> list[ReconcileItem]: ...

    async def find_scope_exclusions(self, tenant: str, run_id: str) -> list[ScopeExclusion]: ...

    async def save_scope_exclusions(
        self, tenant: str, run_id: str, exclusions: Sequence[ScopeExclusion]
    ) -> None: ...

    async def find_manifest(
        self, tenant: str, run_id: str, manifest_hash: str
    ) -> tuple[Manifest, str | None] | None: ...


class OperationStore(Protocol):
    async def operations(self, manifest_hash: str) -> tuple[ExecOperation, ...]: ...


# One write of the run's plan as a browser shows it: what it does and how far it got.
@dataclass(frozen=True, slots=True)
class OperationView:
    operation_id: str
    level: int
    entity: str
    kind: str
    target: str
    tool: str
    status: str
    created: bool
    error: str | None


# A decision with what its options do, for people (ADR-079): the catalog's texts by decision
# kind, and the entity skill's own conflict and source options.
@dataclass(frozen=True, slots=True)
class DecisionView:
    decision: Decision
    title: str | None
    option_texts: dict[str, str]


@dataclass(frozen=True, slots=True)
class ExecutionState:
    status: str
    story: tuple[str, ...]
    waiting: tuple[Decision, ...]


# One run's operations, as the CLI and the API both drive them (ADR-079). Each returns models;
# the caller decides how to show them.
@dataclass(frozen=True, slots=True)
class Runs:
    settings: Settings
    client: Client
    store: ScopeStore | None = None
    execution_store: OperationStore | None = None
    catalog: Catalog | None = None
    skills: Mapping[str, Skill] = field(default_factory=dict)

    @classmethod
    async def connect(
        cls,
        settings: Settings,
        store: ScopeStore | None = None,
        execution_store: OperationStore | None = None,
        catalog: Catalog | None = None,
        skills: Mapping[str, Skill] | None = None,
    ) -> "Runs":
        client = await connect_temporal(settings)
        return cls(settings, client, store, execution_store, catalog, dict(skills or {}))

    def _store(self) -> ScopeStore:
        if self.store is None:
            raise ConfigError("this command has no run store")
        return self.store

    def _run(self, run_id: str) -> WorkflowHandle[DiscoverPlanOrg, DiscoveryResult]:
        return discovery_handle(self.client, self.settings.tenant, run_id)

    async def start(
        self, run_id: str, started_by: str
    ) -> WorkflowHandle[DiscoverPlanOrg, DiscoveryResult]:
        try:
            run = discovery_run_input(self.settings, run_id, started_by=started_by)
        except ValidationError as error:
            raise ConfigError(f"invalid run: {describe_validation_error(error)}") from None
        return await start_discovery(self.client, self.settings.temporal.control_queue, run)

    async def state(self, run_id: str) -> RunState:
        handle = self._run(run_id)
        status = await _status(handle)
        if status == "not_started":
            raise ConfigError(f"run {run_id} has not been started")
        story = tuple(await handle.query(DiscoverPlanOrg.story))
        progress = await handle.query(DiscoverPlanOrg.progress)
        result = await handle.result() if status == "completed" else None
        return RunState(status, progress, story, result)

    async def pending(self, run_id: str) -> tuple[Decision, ...]:
        return tuple(await self._run(run_id).query(DiscoverPlanOrg.pending_decisions))

    async def checklist(self, run_id: str) -> tuple[ChecklistItem, ...]:
        return tuple(await self._run(run_id).query(DiscoverPlanOrg.pending_checklist))

    async def answer_item(self, run_id: str, answer: AnswerChecklist) -> HumanAnswer:
        return await self._run(run_id).execute_update(DiscoverPlanOrg.answer_checklist, answer)

    async def story(self, run_id: str) -> tuple[str, ...]:
        return tuple(await self._run(run_id).query(DiscoverPlanOrg.story))

    # An execution's decisions are answered on its own workflow (doc 10, 12.2; ADR-068).
    async def decide(
        self, run_id: str, answer: AnswerDecision, rollback: bool = False
    ) -> HumanAnswer:
        if answer.decision_id.startswith(EXECUTION_DECISION):
            found = execution_handle(self.client, self.settings.tenant, run_id, rollback=rollback)
            return await found.execute_update(ExecuteLevels.answer_decision, answer)
        return await self._run(run_id).execute_update(DiscoverPlanOrg.answer_decision, answer)

    async def explained(
        self, decisions: Sequence[Decision], run_id: str
    ) -> tuple[DecisionView, ...]:
        items: list[ReconcileItem] = []
        if self.store is not None and any(d.id.startswith(RECONCILE) for d in decisions):
            items = await self.store.find_reconcile_items(self.settings.tenant, run_id)
        entities = {reconcile_decision_id(i.entity, i.key): i.entity for i in items}
        return tuple(self._explain(d, entities.get(d.id)) for d in decisions)

    def _explain(self, decision: Decision, entity: str | None) -> DecisionView:
        own: dict[str, str] = {}
        skill = self.skills.get(entity) if entity else None
        if skill is not None:
            own = {o.key: o.text for o in skill.front_matter.conflict_options}
        if decision.id.startswith(SOURCE):
            own = self._source_texts(decision.options)
        texts = self.catalog.option_texts(decision.id, own) if self.catalog else own
        kind = self.catalog.decision(decision.id) if self.catalog else None
        shown = {o: texts[o] for o in decision.options if o in texts}
        return DecisionView(decision, kind.title if kind else None, shown)

    # A source decision names no entity in its id; the skill whose source options are exactly
    # the decision's options is the one that asked.
    def _source_texts(self, options: Sequence[str]) -> dict[str, str]:
        for skill in self.skills.values():
            asked = skill.front_matter.source_options
            if asked is not None and {o.key for o in asked.options} == set(options):
                return {o.key: o.text for o in asked.options}
        return {}

    # ADR-079: every object the plan wants, and the ones a human left out. The set may change
    # only while the run waits on the scope decision.
    async def scope(self, run_id: str) -> ScopeView:
        store, tenant = self._store(), self.settings.tenant
        waiting = {d.id for d in await self.pending(run_id)}
        items = [i for i in await store.find_reconcile_items(tenant, run_id)
                 if i.classification != "orphan"]  # fmt: skip
        left_out = await store.find_scope_exclusions(tenant, run_id)
        return ScopeView(SCOPE_DECISION in waiting, tuple(items), tuple(left_out))

    async def choose_scope(
        self, run_id: str, left_out: Sequence[tuple[str, str]], by: str, reason: str, at: datetime
    ) -> ScopeView:
        if by not in self.settings.control.roles.operator:
            raise ConfigError(f"{by} is not an operator of {self.settings.tenant}")
        view = await self.scope(run_id)
        if not view.open:
            raise ConfigError(f"run {run_id} is not waiting for its scope")
        known = {(i.entity, i.key) for i in view.items}
        unknown = sorted(f"{e}:{k}" for e, k in set(left_out) - known)
        if unknown:
            raise ConfigError(f"not in the plan: {', '.join(unknown)}")
        try:
            chosen = [ScopeExclusion(entity=e, key=k, by=by, reason=reason, at=at)
                      for e, k in sorted(set(left_out))]  # fmt: skip
        except ValidationError as error:
            raise ConfigError(f"invalid scope: {describe_validation_error(error)}") from None
        await self._store().save_scope_exclusions(self.settings.tenant, run_id, chosen)
        return ScopeView(True, view.items, tuple(chosen))

    # The sealed plan's writes, in plan order, with each one's execution status.
    async def operations(self, run_id: str) -> tuple[OperationView, ...]:
        result = await self._run(run_id).result()
        if result.plan is None or result.plan.manifest_hash is None:
            return ()
        manifest_hash = result.plan.manifest_hash
        found = await self._store().find_manifest(self.settings.tenant, run_id, manifest_hash)
        if found is None or self.execution_store is None:
            raise ConfigError(f"run {run_id} has no stored plan")
        done = {op.operation_id: op for op in await self.execution_store.operations(manifest_hash)}
        views = []
        for op in found[0].operations:
            ran = done.get(op.operation_id)
            views.append(OperationView(
                operation_id=op.operation_id, level=op.level or 0, entity=op.entity or "",
                kind=op.kind or "", target=op.target or "", tool=op.tool,
                status=ran.status if ran else "pending", created=ran.created if ran else False,
                error=ran.error if ran else None,
            ))  # fmt: skip
        return tuple(sorted(views, key=lambda v: (v.level, v.entity, v.target)))

    async def plan(self, run_id: str) -> PendingPlan | None:
        return await self._run(run_id).query(DiscoverPlanOrg.pending_plan)

    async def approve_plan(self, run_id: str, update: ApprovePlan) -> HumanAnswer:
        return await self._run(run_id).execute_update(DiscoverPlanOrg.approve_plan, update)

    async def _approved_plan(self, run_id: str, what: str) -> str:
        result = await self._run(run_id).result()
        approval = result.plan_approval
        if (result.plan is None or result.plan.manifest_hash is None or approval is None
                or approval.outcome != "approved"):  # fmt: skip
            raise ConfigError(f"run {run_id} has no approved plan to {what}")
        return result.plan.manifest_hash

    # Doc 10, 12.2 (ADR-068): the run's approved plan, executed level by level; entities narrows
    # this execution to some entities, and targets to some named objects.
    async def execute(
        self, run_id: str, by: str, entities: tuple[str, ...], targets: tuple[str, ...] = ()
    ) -> tuple[str, str]:
        manifest_hash = await self._approved_plan(run_id, "execute")
        pack = load_skill_pack(self.settings.skills.path).ref
        handle = await start_execution(self.client, self.settings, run_id, manifest_hash, pack,
                                       by, entities, targets)  # fmt: skip
        return handle.id, manifest_hash

    async def execution(self, run_id: str, rollback: bool = False) -> ExecutionState:
        handle = execution_handle(self.client, self.settings.tenant, run_id, rollback=rollback)
        status = await _status(handle)
        if status == "not_started":
            return ExecutionState(status, (), ())
        story = tuple(await handle.query(ExecuteLevels.story))
        waiting = tuple(await handle.query(ExecuteLevels.pending_decisions))
        return ExecutionState(status, story, waiting)

    # Doc 10, 12.4 (ADR-078): an approver undoes what the run's execution created, before
    # cutover.
    async def roll_back(
        self, run_id: str, by: str, from_level: int, reason: str
    ) -> WorkflowHandle[RollbackExecution, RollbackReport]:
        result = await self._run(run_id).result()
        if result.plan is None or result.plan.manifest_hash is None:
            raise ConfigError(f"run {run_id} has no plan to roll back")
        pack = load_skill_pack(self.settings.skills.path).ref
        return await start_rollback(self.client, self.settings, run_id, result.plan.manifest_hash,
                                    pack, by, from_level, reason)  # fmt: skip


_STATUS = {
    WorkflowExecutionStatus.RUNNING: "running",
    WorkflowExecutionStatus.COMPLETED: "completed",
    WorkflowExecutionStatus.FAILED: "failed",
    WorkflowExecutionStatus.CANCELED: "canceled",
    WorkflowExecutionStatus.TERMINATED: "terminated",
    WorkflowExecutionStatus.CONTINUED_AS_NEW: "running",
    WorkflowExecutionStatus.TIMED_OUT: "timed_out",
}


async def _status[W, R](handle: WorkflowHandle[W, R]) -> str:
    try:
        described = await handle.describe()
    except RPCError as error:
        if error.status == RPCStatusCode.NOT_FOUND:
            return "not_started"
        raise
    return _STATUS.get(described.status, "running") if described.status else "running"
