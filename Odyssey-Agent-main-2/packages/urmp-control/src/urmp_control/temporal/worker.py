import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import httpx
import httpx2
from temporalio.client import Client, WorkflowHandle
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.worker import Worker
from urmp_contracts.discovery import ActivityTimeouts, DiscoveryResult, RunInput
from urmp_contracts.domains import load_domain_catalog
from urmp_contracts.errors import ConfigError
from urmp_contracts.execution import (
    BulkTimeouts,
    ExecuteInput,
    ExecutionReport,
    RollbackInput,
    RollbackReport,
    execution_workflow_id,
    rollback_workflow_id,
)
from urmp_contracts.foundation import FoundationSpec
from urmp_contracts.providers import REGIONS_FILE, load_ado_regions
from urmp_contracts.rule_validation import (
    PromotedRule,
    PromoteRuleInput,
    RevalidatedRule,
    RevalidateRuleInput,
    SeededRules,
    SeedRulesInput,
    ValidateRuleInput,
    ValidationReport,
    promotion_workflow_id,
    revalidation_workflow_id,
    seeding_workflow_id,
    validation_workflow_id,
)
from urmp_contracts.rules import RuleRef
from urmp_contracts.runs import endpoint
from urmp_contracts.secret_ref import SecretRef
from urmp_contracts.settings import Settings
from urmp_contracts.skill_pack import load_skill_pack
from urmp_secrets.aws_sm import aws_secrets_client
from urmp_secrets.resolver import resolve_secret_ref, secret_backends

from urmp_control.agents.prompts import check_prompts
from urmp_control.gateway_client import GatewaySessions
from urmp_control.llm.providers import llm_gateway_from_settings, provider_secret_refs
from urmp_control.org_plan import catalog_skill_problems
from urmp_control.storage.artifacts import Artifacts, S3Artifacts, s3_client
from urmp_control.storage.checkpoints import (
    checkpoint_pool,
    postgres_checkpointer,
    setup_checkpoints,
)
from urmp_control.storage.entities import PostgresEntityStore
from urmp_control.storage.execution import PostgresExecutionStore
from urmp_control.storage.llm_calls import PostgresLlmCallStore
from urmp_control.storage.migrations import apply_migrations
from urmp_control.storage.notifications import PostgresNotificationStore
from urmp_control.storage.pools import open_control_pool
from urmp_control.storage.rules import PostgresRuleStore
from urmp_control.storage.runs import PostgresRunStore
from urmp_control.temporal.activities import (
    DiscoveryActivities,
    DiscoveryDeps,
    HumanActivities,
    RuleLibrary,
)
from urmp_control.temporal.execution_activities import ExecutionActivities
from urmp_control.temporal.execution_workflow import (
    ApplyEntityBatch,
    ExecuteLevels,
    RollbackExecution,
)
from urmp_control.temporal.payloads import data_converter
from urmp_control.temporal.rule_activities import RuleActivities
from urmp_control.temporal.rule_workflow import (
    PromoteRule,
    RevalidateRule,
    SeedRules,
    ValidateRule,
)
from urmp_control.temporal.workflows import DiscoverDomain, DiscoverPlanOrg
from urmp_control.tokens import load_signing_key

if TYPE_CHECKING:
    from mypy_boto3_secretsmanager import SecretsManagerClient

# The control worker's composition root (doc 10, 5.1; ADR-035): every store, client and key is
# built here from the profile, and nowhere else.

logger = logging.getLogger(__name__)

WORKFLOWS: Sequence[type] = (
    DiscoverPlanOrg, DiscoverDomain, ValidateRule, PromoteRule, SeedRules, RevalidateRule,
    ExecuteLevels, ApplyEntityBatch, RollbackExecution,
)  # fmt: skip
# Model calls can take minutes on long prompts; a tool call returns or turns into an artifact
# within the gateway's own provider timeout.
LLM_HTTP_TIMEOUT = httpx.Timeout(120.0, connect=10.0)
GATEWAY_TIMEOUT = httpx2.Timeout(60.0, connect=10.0)


def utc_now() -> datetime:
    return datetime.now(UTC)


def discovery_workflow_id(tenant: str, run_id: str) -> str:
    return f"{tenant}.{run_id}.discover"


# The profile's roles, reminder interval and accepted constraints are fixed into the run when it
# starts (ADR-037, ADR-040). The topology decision gives it its scopes (ADR-041).
def discovery_run_input(settings: Settings, run_id: str, *, started_by: str) -> RunInput:
    temporal = settings.temporal
    return RunInput(
        tenant=settings.tenant,
        run_id=run_id,
        timeouts=ActivityTimeouts(
            attempt_seconds=temporal.activity_attempt_seconds,
            total_seconds=temporal.activity_total_seconds,
        ),
        started_by=started_by,
        roles=settings.control.roles,
        reminder_seconds=settings.control.reminder_seconds,
        accepted_constraints=settings.control.accepted_constraints,
        scope_selection=settings.plan.scope_selection,
    )


# A sandbox validation of a stored rule (doc 10, 11.3; ADR-065), started by an operator, for
# example once the pack has a scenario for the rule's feature.
def validation_input(
    settings: Settings, run_id: str, rule: RuleRef, pack: str, *, started_by: str
) -> ValidateRuleInput:
    temporal = settings.temporal
    return ValidateRuleInput(
        tenant=settings.tenant, run_id=run_id, rule=rule, pack=pack,
        workflow_id=validation_workflow_id(settings.tenant, run_id), started_by=started_by,
        roles=settings.control.roles, reminder_seconds=settings.control.reminder_seconds,
        timeouts=ActivityTimeouts(attempt_seconds=temporal.activity_attempt_seconds,
                                  total_seconds=temporal.activity_total_seconds),
    )  # fmt: skip


async def start_validation(
    client: Client, queue: str, task: ValidateRuleInput
) -> WorkflowHandle[ValidateRule, ValidationReport]:
    return await client.start_workflow(
        ValidateRule.run, task, id=task.workflow_id, task_queue=queue,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )  # fmt: skip


# What every operator rule workflow carries besides its own fields.
def _rule_task(
    settings: Settings, workflow_id: str, started_by: str, **own: object
) -> dict[str, object]:
    temporal = settings.temporal
    return {
        "tenant": settings.tenant, "workflow_id": workflow_id, "started_by": started_by,
        "roles": settings.control.roles, "reminder_seconds": settings.control.reminder_seconds,
        "timeouts": ActivityTimeouts(attempt_seconds=temporal.activity_attempt_seconds,
                                     total_seconds=temporal.activity_total_seconds),
        **own,
    }  # fmt: skip


# Promotion of an approved tenant rule to global (doc 10, 11.4; ADR-066), an operator's opt-in.
async def promote(
    client: Client, settings: Settings, run_id: str, rule: RuleRef, pack: str, started_by: str
) -> PromotedRule:
    workflow_id = promotion_workflow_id(settings.tenant, run_id)
    task = PromoteRuleInput.model_validate(
        _rule_task(settings, workflow_id, started_by, run_id=run_id, rule=rule, pack=pack)
    )
    handle = await client.start_workflow(
        PromoteRule.run, task, id=task.workflow_id, task_queue=settings.temporal.control_queue,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )  # fmt: skip
    return await handle.result()


# A version its cases rejected, validated again once the pack changed (doc 10, 11.4; ADR-066).
async def revalidate(
    client: Client, settings: Settings, run_id: str, rule: RuleRef, pack: str, started_by: str
) -> RevalidatedRule:
    workflow_id = revalidation_workflow_id(settings.tenant, run_id)
    task = RevalidateRuleInput.model_validate(
        _rule_task(settings, workflow_id, started_by, run_id=run_id, rule=rule, pack=pack)
    )
    handle = await client.start_workflow(
        RevalidateRule.run, task, id=task.workflow_id, task_queue=settings.temporal.control_queue,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )  # fmt: skip
    return await handle.result()


# The pack's seed rules into the library, each validated on its own (doc 10, 11.4; ADR-066).
async def seed(
    client: Client, settings: Settings, run_id: str, pack: str, started_by: str
) -> SeededRules:
    workflow_id = seeding_workflow_id(settings.tenant, run_id)
    task = SeedRulesInput.model_validate(
        _rule_task(settings, workflow_id, started_by, run_id=run_id, pack=pack)
    )
    handle = await client.start_workflow(
        SeedRules.run, task, id=task.workflow_id, task_queue=settings.temporal.control_queue,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )  # fmt: skip
    return await handle.result()


def bulk_timeouts(settings: Settings) -> BulkTimeouts:
    execution = settings.execution
    return BulkTimeouts(total_seconds=execution.bulk_total_seconds,
                        heartbeat_seconds=execution.bulk_heartbeat_seconds,
                        poll_seconds=execution.bulk_poll_seconds)  # fmt: skip


# Execution of an approved plan (doc 10, 12.2; ADR-068): an operator starts it. A finished
# execution may be started again, for other entities or after a fix; what succeeded is not run
# again.
async def start_execution(
    client: Client,
    settings: Settings,
    run_id: str,
    manifest_hash: str,
    pack: str,
    started_by: str,
    entities: tuple[str, ...] = (),
    targets: tuple[str, ...] = (),
) -> WorkflowHandle[ExecuteLevels, ExecutionReport]:
    workflow_id = execution_workflow_id(settings.tenant, run_id)
    task = ExecuteInput.model_validate(_rule_task(
        settings, workflow_id, started_by, run_id=run_id, manifest_hash=manifest_hash, pack=pack,
        entities=entities, targets=targets, batch_size=settings.execution.batch_size,
        max_batches=settings.execution.max_batches, bulk=bulk_timeouts(settings),
    ))  # fmt: skip
    return await client.start_workflow(
        ExecuteLevels.run, task, id=workflow_id, task_queue=settings.temporal.control_queue,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
    )  # fmt: skip


def execution_handle(
    client: Client, tenant: str, run_id: str, *, rollback: bool = False
) -> WorkflowHandle[ExecuteLevels, ExecutionReport]:
    found = execution_workflow_id(tenant, run_id)
    if rollback:
        found = f"{rollback_workflow_id(tenant, run_id)}.execute"
    return client.get_workflow_handle_for(ExecuteLevels.run, found)


# Doc 10, 12.4 (ADR-078): an approver rolls back what the run's execution created, from a level
# up, with why. Its deletes run as an execution of their own.
async def start_rollback(
    client: Client,
    settings: Settings,
    run_id: str,
    manifest_hash: str,
    pack: str,
    requested_by: str,
    from_level: int,
    reason: str,
) -> WorkflowHandle[RollbackExecution, RollbackReport]:
    workflow_id = rollback_workflow_id(settings.tenant, run_id)
    execution = ExecuteInput.model_validate(_rule_task(
        settings, workflow_id, requested_by, run_id=run_id, manifest_hash=manifest_hash,
        pack=pack, batch_size=settings.execution.batch_size,
        max_batches=settings.execution.max_batches, bulk=bulk_timeouts(settings),
    ))  # fmt: skip
    task = RollbackInput(execution=execution, from_level=from_level,
                         requested_by=requested_by, reason=reason)  # fmt: skip
    return await client.start_workflow(
        RollbackExecution.run, task, id=workflow_id, task_queue=settings.temporal.control_queue,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )  # fmt: skip


def validation_handle(
    client: Client, tenant: str, run_id: str
) -> WorkflowHandle[ValidateRule, ValidationReport]:
    return client.get_workflow_handle_for(ValidateRule.run, validation_workflow_id(tenant, run_id))


# Starting a run that is already going returns that run; a finished run may be started again,
# and finds the sets it already stored.
async def start_discovery(
    client: Client, queue: str, run: RunInput
) -> WorkflowHandle[DiscoverPlanOrg, DiscoveryResult]:
    return await client.start_workflow(
        DiscoverPlanOrg.run,
        run,
        id=discovery_workflow_id(run.tenant, run.run_id),
        task_queue=queue,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
    )


def discovery_handle(
    client: Client, tenant: str, run_id: str
) -> WorkflowHandle[DiscoverPlanOrg, DiscoveryResult]:
    return client.get_workflow_handle_for(
        DiscoverPlanOrg.run, discovery_workflow_id(tenant, run_id)
    )


async def connect_temporal(settings: Settings) -> Client:
    temporal = settings.temporal
    return await Client.connect(
        temporal.address,
        namespace=temporal.namespace,
        data_converter=data_converter(temporal.max_payload_bytes),
    )


@asynccontextmanager
async def discovery_worker(
    client: Client, queue: str, deps: DiscoveryDeps, notifications: PostgresNotificationStore
) -> AsyncIterator[Worker]:
    activities = [
        *DiscoveryActivities(deps).all(),
        *RuleActivities(deps).all(),
        *ExecutionActivities(deps).all(),
        *HumanActivities(deps.tenant, notifications).all(),
    ]
    async with Worker(
        client, task_queue=queue, workflows=WORKFLOWS, activities=activities
    ) as worker:
        yield worker


def _refs(settings: Settings) -> tuple[SecretRef, ...]:
    return (
        settings.storage.postgres_dsn_ref,
        settings.control.caller_token_signing_key_ref,
        *provider_secret_refs(settings.llm),
    )


# The run API's store of a run's objects and scope (ADR-079): its own pool on the profile's
# database, which the worker has migrated.
@asynccontextmanager
async def run_store(
    settings: Settings,
    environ: Mapping[str, str],
    aws_secrets: Callable[[], "SecretsManagerClient"] = aws_secrets_client,
) -> AsyncIterator[tuple[PostgresRunStore, PostgresExecutionStore]]:
    ref = settings.storage.postgres_dsn_ref
    backends = secret_backends((ref,), environ, aws_secrets)
    dsn = (await asyncio.to_thread(resolve_secret_ref, ref, backends)).get_secret_value()
    pool = await open_control_pool(dsn, max_size=settings.control.postgres_pool_max_size)
    try:
        yield PostgresRunStore(pool), PostgresExecutionStore(pool)
    finally:
        await pool.close()


# gateway_transport and llm_transport are the network unless a test serves the gateway app in
# process or answers for the model provider.
@asynccontextmanager
async def control_worker(
    settings: Settings,
    environ: Mapping[str, str],
    *,
    gateway_transport: httpx2.AsyncBaseTransport | None = None,
    llm_transport: httpx.AsyncBaseTransport | None = None,
    aws_secrets: Callable[[], "SecretsManagerClient"] = aws_secrets_client,
    artifacts: Artifacts | None = None,
) -> AsyncIterator[Worker]:
    backends = secret_backends(_refs(settings), environ, aws_secrets)

    async def secret(ref: SecretRef) -> str:
        value = await asyncio.to_thread(resolve_secret_ref, ref, backends)
        return value.get_secret_value()

    pack = load_skill_pack(settings.skills.path)
    check_prompts(pack)
    domains = load_domain_catalog(pack.root, settings.source.provider)
    problems = catalog_skill_problems(domains, pack, settings.source.provider)
    if problems:
        raise ConfigError("; ".join(problems))
    logger.info("skill pack loaded pack=%s hash=%s", pack.ref, pack.digest)
    key = load_signing_key(await secret(settings.control.caller_token_signing_key_ref))
    dsn = await secret(settings.storage.postgres_dsn_ref)
    size = settings.control.postgres_pool_max_size
    async with AsyncExitStack() as stack:
        pool = await open_control_pool(dsn, max_size=size)
        stack.push_async_callback(pool.close)
        async with pool.connection() as conn:
            await apply_migrations(conn)
        checkpoints = checkpoint_pool(dsn, max_size=size)
        await checkpoints.open(wait=True)
        stack.push_async_callback(checkpoints.close)
        await setup_checkpoints(checkpoints)
        llm_http = await stack.enter_async_context(
            httpx.AsyncClient(
                timeout=LLM_HTTP_TIMEOUT, follow_redirects=False, transport=llm_transport
            )
        )
        llm = llm_gateway_from_settings(
            settings.llm, llm_http, backends, PostgresLlmCallStore(pool)
        )
        sessions = GatewaySessions(
            str(settings.gateway.url),
            key,
            ttl_seconds=settings.temporal.activity_attempt_seconds,
            clock=utc_now,
            timeout=GATEWAY_TIMEOUT,
            transport=gateway_transport,
        )
        deps = DiscoveryDeps(
            tenant=settings.tenant,
            source_provider=settings.source.provider,
            pack=pack,
            sessions=sessions,
            llm=llm,
            checkpointer=postgres_checkpointer(checkpoints),
            entities=PostgresEntityStore(pool),
            limits=settings.agents,
            runs=PostgresRunStore(pool),
            source=endpoint(settings.source.provider, settings.source.org),
            target=endpoint(settings.target.provider, settings.target.org),
            regions=load_ado_regions(pack.root / REGIONS_FILE),
            target_emu=settings.target.emu,
            foundation=FoundationSpec.of(settings.target),
            artifacts=artifacts
            or S3Artifacts(s3_client(settings.storage), settings.storage.s3_bucket),
            domains=domains,
            rules=RuleLibrary(
                PostgresRuleStore(pool),
                f"{settings.source.provider}->{settings.target.provider}",
                settings.rules.search,
            ),
            execution=PostgresExecutionStore(pool),
            plan=settings.plan,
        )
        client = await connect_temporal(settings)
        queue = settings.temporal.control_queue
        notifications = PostgresNotificationStore(pool)
        async with discovery_worker(client, queue, deps, notifications) as worker:
            logger.info("control worker ready queue=%s tenant=%s", queue, settings.tenant)
            yield worker
