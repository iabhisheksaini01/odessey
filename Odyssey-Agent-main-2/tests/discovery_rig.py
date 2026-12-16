import asyncio
import secrets
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2
from ado_replay import ado_client, real_now
from ado_replay import fixture as ado_fixture
from discovery_fakes import DOMAINS, FOUNDATION, REGIONS, REPO_PACK, TENANT, WithTopology
from eval_rig import SkillRecordings
from extraction_rig import PACK, REPO_SKILL
from gateway_fakes import SCOPES as POLICY
from gateway_fakes import SIGNING_KEY, gateway
from github_replay import GitHubTarget, gei_client, github_client
from llm_fakes import Scripted
from llm_fakes import gateway as llm_gateway
from mcp_helpers import BASE, asgi_transport
from object_store_helpers import s3_client, scratch_bucket
from postgres_helpers import scratch_database
from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from sandbox_github import SandboxGitHub, sandbox_client
from temporalio.client import (
    Client,
    WorkflowExecutionStatus,
    WorkflowHandle,
    WorkflowQueryFailedError,
    WorkflowUpdateFailedError,
)
from temporalio.service import RPCError, RPCStatusCode
from topology_fixtures import OrgRecordings
from urmp_contracts.discovery import ActivityTimeouts, DiscoveryResult, ExtractionMode, RunInput
from urmp_contracts.execution import ExecuteInput
from urmp_contracts.human import AnswerDecision, ApprovePlan, Decision, HumanAnswer, RoleGrants
from urmp_contracts.rule_validation import SeedRulesInput
from urmp_contracts.settings import AgentLimits
from urmp_contracts.skill_pack import SkillPack
from urmp_contracts.topology import TopologyQuestion
from urmp_control.agents.topology import TOPOLOGY_AGENT
from urmp_control.foundation import FOUNDATION_WORKER
from urmp_control.gateway_client import GatewaySessions
from urmp_control.identities import IDENTITY_READER
from urmp_control.llm.gateway import ChatProvider
from urmp_control.org_plan import source_skills
from urmp_control.plan_dry_run import PLAN_WORKER
from urmp_control.probes import MODE_PROBE
from urmp_control.snapshot import SNAPSHOT_READER
from urmp_control.storage.artifacts import S3Artifacts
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
from urmp_control.storage.rules import PostgresRuleStore
from urmp_control.storage.runs import PostgresRunStore
from urmp_control.temporal.activities import ORG_KEY, WINDOWS_READER, DiscoveryDeps, RuleLibrary
from urmp_control.temporal.human import APPROVE
from urmp_control.temporal.payloads import data_converter
from urmp_control.temporal.worker import discovery_worker, start_discovery
from urmp_control.temporal.workflows import (
    DOMAIN_DECISION,
    FOUNDATION_DECISION,
    INCLUDE,
    SKIP,
    SNAPSHOT_DECISION,
    TOPOLOGY_DECISION,
    DiscoverPlanOrg,
)
from urmp_control.topology import TOPOLOGY_READER
from urmp_gateway.jobs import BulkJobStore
from urmp_gateway.pipeline import outbound
from urmp_gateway.pipeline.authz import ApprovedManifests
from urmp_gateway.pipeline.handler import SANDBOX_CLIENT, Gateway
from urmp_gateway.pipeline.ledger import InMemoryLedger, LedgerRow
from urmp_gateway.pipeline.rates import RATE_LIMITS
from urmp_gateway.pipeline.shape import ArtifactStore
from urmp_gateway.registry import GEI_CLIENT, ToolSpec
from urmp_gateway.runner import JobRunner
from urmp_gateway.storage.artifacts import S3ArtifactStore
from urmp_gateway.storage.jobs import PostgresBulkJobStore
from urmp_gateway.storage.manifests import PostgresApprovedManifests
from urmp_gateway.storage.migrations import apply_migrations as apply_gateway_migrations
from urmp_gateway.toolboxes import GATEWAY_TOOLS
from urmp_gateway.toolboxes.github.attested import AttestedMap
from urmp_gateway.toolboxes.github.gei import gei_tools
from urmp_gateway.toolboxes.github.lfs import lfs_tools
from urmp_secrets.store import FileSecretStore, SecretStore

# WF1 up to discovery on the local Temporal (doc 10, 5.1; ADR-035): the real workflows and
# activities, a real Postgres for entities, llm_calls, agent checkpoints and bulk jobs, the real
# gateway with the real tools serving recordings: the repo skill's, the org probe's and the
# topology reads' from the seeded org, and the target org's from the POC GitHub org. Bulk jobs
# (ADR-044) run in the gateway's job runner beside it and write to a bucket on the local
# RustFS, which control reads back. Only the model is scripted.

Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]
URL = f"{BASE}/mcp"
SOURCE = REPO_SKILL.front_matter.provider
PROVIDER_PAIR = f"{SOURCE}->github"
TIMEOUTS = ActivityTimeouts(attempt_seconds=60, total_seconds=120)
DISCOVER_SECONDS = 60
STARTER = "user:starter-1"
APPROVER = "user:approver-1"
OPERATOR = "user:ops-1"
RULE_APPROVER = "user:rule-approver-1"
SECOND_RULE_APPROVER = "user:rule-approver-2"
ROLES = RoleGrants(
    operator=(STARTER, OPERATOR), approver=(STARTER, APPROVER),
    rule_approver=(RULE_APPROVER, SECOND_RULE_APPROVER),
)  # fmt: skip
# The project the test gateway's deny rule names. Its topology reads are refused, so the scripted
# Topology Agent suggests excluding it; a run that includes it sees the refusal in discovery.
DENIED = {"project": str(POLICY.denied[0].project)}
WITH_DENIED = {DENIED["project"]: INCLUDE}
# The recorded source is in Central India and the target on github.com (ADR-040). Runs accept
# that hard stop up front unless a test is about the decision.
ACCEPTED = ("residency-mismatch",)
ORG_PROBE = "connection_data.services"


# The rig replays recordings, so it reads the whole pack (about 250 reads) in seconds; the
# production budget would park it for most of a 5-minute window. Throttling has its own tests
# (tests/unit/gateway/test_rates.py, and a 429 in test_discovery_workflow.py).
RIG_LIMITS = RATE_LIMITS.model_copy(
    update={"ado": RATE_LIMITS.ado.model_copy(update={
        "global_tstu": RATE_LIMITS.ado.global_tstu.model_copy(update={"budget": 1000})
    })}
)  # fmt: skip


# Every source skill's recordings, the org probe that provider resolution makes before them,
# and the topology reads; the first request to each path in failing answers 503, and every
# request under a refused path 401.
def source_recordings(
    recordings: SkillRecordings | None = None,
    failing: tuple[str, ...] = (),
    refused: tuple[str, ...] = (),
) -> OrgRecordings:
    served = recordings or SkillRecordings(*source_skills(PACK, SOURCE).values())
    probe = ado_fixture(ORG_PROBE)
    served.add(probe)
    return OrgRecordings(served, failing, refused)


# The target keeps what the foundation writes; the gateway reads approved manifests from the
# run store, as a deployed gateway does.
def discovery_gateway(
    pack: SkillPack = REPO_PACK,
    recordings: SkillRecordings | None = None,
    ledger: InMemoryLedger | None = None,
    failing: tuple[str, ...] = (),
    *,
    target: GitHubTarget | None = None,
    manifests: ApprovedManifests | None = None,
    jobs: BulkJobStore | None = None,
    artifacts: ArtifactStore | None = None,
    sandbox: SandboxGitHub | None = None,
    attested: AttestedMap | None = None,
    refused: tuple[str, ...] = (),
    secrets: SecretStore | None = None,
) -> Gateway:
    grants = {ref: s.tools.read_grants() for ref, s in pack.skills.items() if s.tools}
    github = target or GitHubTarget()
    return gateway(
        specs=rig_tools(github),
        clients={
            "ado": ado_client(
                source_recordings(recordings, failing, refused), real_now, RIG_LIMITS
            ),
            "github": github_client(github, real_now),
            GEI_CLIENT: gei_client(github, real_now),
            SANDBOX_CLIENT: sandbox_client(sandbox or SandboxGitHub(), real_now),
        },
        skill_tools=grants,
        ledger=ledger,
        secrets=secrets,
        manifests=manifests,
        jobs=jobs,
        artifacts=artifacts,
        attested=attested,
    )


# The gateway's tools, with GEI's job reading its migration every 50 ms rather than every 30 s.
async def _no_wait(seconds: float) -> None:
    await asyncio.sleep(0.05)


# git for the LFS push runs on the target's fake (tests plant LFS objects on its remotes).
def rig_tools(target: GitHubTarget) -> tuple[ToolSpec, ...]:
    return (
        *(
            s
            for s in GATEWAY_TOOLS
            if not s.name.startswith(("bulk.gei.migrate_repo", "bulk.lfs."))
        ),
        *gei_tools(sleep=_no_wait, poll=0.05),
        *lfs_tools(run=target.git),
    )


# A fresh run id per run: a test killed while its run waits for a decision leaves that run on
# the server, and the next test must not attach to it (start_discovery returns a running run).
# The topology decision gives the run its scopes; only the payload test passes any.
# Seeding the rule library on the rig's queue and pack (doc 10, 11.4; ADR-066).
def seed_input(r: "Rig") -> SeedRulesInput:
    run_id = f"run_{secrets.token_hex(6)}"
    return SeedRulesInput(
        tenant=TENANT, run_id=run_id, pack=r.deps.pack.ref, workflow_id=f"seed-{run_id}",
        started_by=OPERATOR, roles=ROLES, timeouts=TIMEOUTS, reminder_seconds=3600,
    )  # fmt: skip


def run_input(
    scopes: tuple[dict[str, str], ...] = (),
    reminder_seconds: int = 3600,
    timeouts: ActivityTimeouts = TIMEOUTS,
    accepted: tuple[str, ...] = ACCEPTED,
) -> RunInput:
    return RunInput(
        tenant=TENANT,
        run_id=f"run_{secrets.token_hex(6)}",
        scopes=scopes,
        timeouts=timeouts,
        started_by=STARTER,
        roles=ROLES,
        reminder_seconds=reminder_seconds,
        accepted_constraints=accepted,
    )


@dataclass
class Rig:
    client: Client
    queue: str
    pool: Pool
    ledger: InMemoryLedger
    deps: DiscoveryDeps
    topology: WithTopology
    target: GitHubTarget
    # An approver who did not start the run approves each run's sealed plan while a worker
    # runs (ADR-060), unless the test answers plans itself.
    approve_plans: bool = True
    # The sandbox org's GitHub, for rule validations (ADR-065).
    sandbox: SandboxGitHub = field(default_factory=SandboxGitHub)

    @asynccontextmanager
    async def worker(self) -> AsyncIterator[None]:
        notifications = PostgresNotificationStore(self.pool)
        async with discovery_worker(self.client, self.queue, self.deps, notifications):
            approver = (asyncio.create_task(approve_plans_on(self.client, self.queue))
                        if self.approve_plans else None)  # fmt: skip
            try:
                yield
            finally:
                if approver is not None:
                    approver.cancel()

    # Started, with its topology decided and the foundation answered: each answer is the default
    # unless choices, topology or foundation names it. A run with bulk invocations also asks the
    # snapshot decision, answered with snapshot when a test names it.
    async def begin(
        self,
        run: RunInput,
        choices: Mapping[str, str] | None = None,
        topology: str | None = None,
        foundation: str = SKIP,
        snapshot: str | None = None,
    ) -> "Handle":
        handle = await start_discovery(self.client, self.queue, run)
        await self.decide_topology(handle, run, choices, topology, foundation)
        if snapshot is not None:
            (asked,) = await waiting(handle, [SNAPSHOT_DECISION])
            await answer(handle, asked, snapshot)
        return handle

    # A run left waiting for a human never ends (ADR-037); a test fails rather than hangs.
    async def discover(
        self,
        run: RunInput,
        choices: Mapping[str, str] | None = None,
        snapshot: str | None = None,
    ) -> DiscoveryResult:
        handle = await self.begin(run, choices, snapshot=snapshot)
        return await asyncio.wait_for(handle.result(), timeout=DISCOVER_SECONDS)

    async def decide_topology(
        self,
        handle: "Handle",
        run: RunInput,
        choices: Mapping[str, str] | None = None,
        topology: str | None = None,
        foundation: str | None = SKIP,
    ) -> TopologyQuestion:
        return await decide_topology(handle, self.deps.runs, run, choices, topology, foundation)

    async def question(self, run: RunInput) -> TopologyQuestion:
        return await topology_question(self.deps.runs, run)

    async def rows(self, sql: str, *params: Any) -> list[tuple[Any, ...]]:
        async with self.pool.connection() as conn:
            cursor = await conn.execute(sql.encode("utf-8"), params or None)
            return await cursor.fetchall()

    # Every call but the reads of things as they are now: the foundation check, identity
    # resolution and the target snapshot judge the target now (a person may have accepted an
    # invitation since), the quiet windows judge the recent pipeline runs and the dry run plans
    # each write against the target now, so a restarted run makes them again (ADR-043, ADR-053,
    # ADR-055, ADR-058, ADR-059); saved source reads are not made again.
    def source_rows(self) -> list[LedgerRow]:
        target_readers = (FOUNDATION_WORKER, IDENTITY_READER, SNAPSHOT_READER, WINDOWS_READER,
                          PLAN_WORKER)  # fmt: skip
        return [row for row in self.ledger.rows() if row.entry.principal not in target_readers]

    def calls(self, tool: str) -> list[str]:
        return [row.entry.outcome for row in self.ledger.rows() if row.entry.tool == tool]

    # The calls discovery's extraction made, without the topology reads and the volume probes
    # (ADR-044) before it.
    def discovery_calls(self, tool: str) -> list[str]:
        return [
            row.entry.outcome
            for row in self.ledger.rows()
            if row.entry.tool == tool and row.entry.principal not in (TOPOLOGY_READER, MODE_PROBE)
        ]

    def probe_calls(self) -> list[str]:
        return [
            row.entry.outcome for row in self.ledger.rows() if row.entry.principal == MODE_PROBE
        ]


# A run left waiting for a human never ends on its own (ADR-037); a test that fails while its
# run waits must not leave it behind. Visibility lags: a run listed as running may have just
# completed, and Temporal answers its terminate with NOT_FOUND.
async def stop_runs(client: Client, queue: str) -> None:
    query = f'TaskQueue="{queue}" AND ExecutionStatus="Running"'
    async for run in client.list_workflows(query):
        handle = client.get_workflow_handle(run.id, run_id=run.run_id)
        try:
            await handle.terminate(reason="test ended")
        except RPCError as error:
            if error.status is not RPCStatusCode.NOT_FOUND:
                raise


# The job runner works beside the gateway, with its tools, clients, ledger and scope policy, as
# `urmp-gateway jobs` does beside a deployed gateway.
@asynccontextmanager
async def job_runner(
    gw: Gateway, jobs: BulkJobStore, ledger: InMemoryLedger
) -> AsyncIterator[None]:
    runner = JobRunner(
        registry=gw.registry,
        jobs=jobs,
        shaper=gw.shaper,
        scopes=gw.scopes,
        ledger=ledger,
        clock=real_now,
        clients=gw.clients,
    )
    stop = asyncio.Event()
    serving = asyncio.create_task(runner.serve(stop))
    try:
        yield
    finally:
        stop.set()
        await serving


@asynccontextmanager
async def rig(
    pack: SkillPack = REPO_PACK,
    provider: ChatProvider | None = None,
    recordings: SkillRecordings | None = None,
    *,
    running: bool = True,
    topology_failure: Exception | None = None,
    failing: tuple[str, ...] = (),
    target: GitHubTarget | None = None,
    mode: ExtractionMode | None = None,
    org_skips: tuple[str, ...] = (),
    org_order: int | None = None,
    approve_plans: bool = True,
    attested: AttestedMap | None = None,
    refused: tuple[str, ...] = (),
) -> AsyncIterator[Rig]:
    model = WithTopology(provider or Scripted(), topology_failure, mode, org_skips, org_order)
    ledger = InMemoryLedger()
    target = target or GitHubTarget()
    sandbox = SandboxGitHub()
    s3 = s3_client()
    with (
        public_dns(), tempfile.TemporaryDirectory() as secret_dir,
        scratch_database() as dsn, scratch_bucket(s3) as bucket,
    ):  # fmt: skip
        pool: Pool = AsyncConnectionPool(dsn, min_size=1, max_size=4, open=False)
        checkpoints = checkpoint_pool(dsn, max_size=4)
        await pool.open()
        await checkpoints.open()
        jobs = PostgresBulkJobStore(pool)
        gw = discovery_gateway(
            pack, recordings, ledger, failing, target=target,
            manifests=PostgresApprovedManifests(pool), jobs=jobs,
            artifacts=S3ArtifactStore(client=s3, bucket=bucket), sandbox=sandbox,
            attested=attested, refused=refused, secrets=FileSecretStore(Path(secret_dir)),
        )  # fmt: skip
        try:
            async with pool.connection() as conn:
                await apply_migrations(conn)
                await apply_gateway_migrations(conn)
            await setup_checkpoints(checkpoints)
            async with AsyncExitStack() as stack:
                transport = await stack.enter_async_context(asgi_transport(gw))
                await stack.enter_async_context(job_runner(gw, jobs, ledger))
                sessions = GatewaySessions(
                    URL,
                    SIGNING_KEY,
                    ttl_seconds=TIMEOUTS.attempt_seconds,
                    clock=real_now,
                    timeout=httpx2.Timeout(10.0),
                    transport=transport,
                )
                deps = DiscoveryDeps(
                    tenant=TENANT,
                    source_provider=SOURCE,
                    pack=pack,
                    sessions=sessions,
                    llm=llm_gateway(model, PostgresLlmCallStore(pool)),
                    checkpointer=postgres_checkpointer(checkpoints),
                    entities=PostgresEntityStore(pool),
                    limits=AgentLimits(),
                    runs=PostgresRunStore(pool),
                    source="azure-devops:contoso-source",
                    target="github:contoso-target",
                    regions=REGIONS,
                    target_emu=False,
                    foundation=FOUNDATION,
                    artifacts=S3Artifacts(client=s3, bucket=bucket),
                    domains=DOMAINS,
                    rules=RuleLibrary(PostgresRuleStore(pool), PROVIDER_PAIR),
                    execution=PostgresExecutionStore(pool),
                )
                client = await Client.connect(
                    "127.0.0.1:7233", namespace="urmp", data_converter=data_converter(100_000)
                )
                queue = f"urmp-test-{secrets.token_hex(6)}"
                r = Rig(client, queue, pool, ledger, deps, model, target, approve_plans, sandbox)
                try:
                    if not running:
                        yield r
                    else:
                        async with r.worker():
                            yield r
                finally:
                    await stop_runs(client, queue)
        finally:
            await checkpoints.close()
            await pool.close()


# A webhook receiver is checked against DNS (ADR-076); the rig's receivers resolve to a public
# documentation address (TEST-NET-3 is not global, so a routable example) instead of the network.
@contextmanager
def public_dns() -> Iterator[None]:
    async def resolve(host: str) -> list[str]:
        return ["93.184.216.34"]

    real = outbound.resolve_host
    outbound.resolve_host = resolve
    try:
        yield
    finally:
        outbound.resolve_host = real


Handle = WorkflowHandle[DiscoverPlanOrg, DiscoveryResult]


# Plays the plan approver for every run on the rig's queue: approves each sealed plan as an
# approver who did not start the run (ADR-060).
async def approve_plans_on(client: Client, queue: str, by: str = APPROVER) -> None:
    query = (f'TaskQueue="{queue}" AND ExecutionStatus="Running" '
             'AND WorkflowType="WF1_DiscoverPlanOrg"')  # fmt: skip
    while True:
        async for run in client.list_workflows(query):
            handle: Handle = client.get_workflow_handle(run.id, run_id=run.run_id)
            # A run may end between the listing and the query.
            with suppress(RPCError, WorkflowQueryFailedError):
                await answer_source_decisions(handle, by)
                await approve_waiting_plan(handle, by)
        await asyncio.sleep(0.2)


# Each disabled-source choice (ADR-070) with its safe default, so a test about something else is
# not held by it; a rig started with approve_plans=False leaves them to the test.
async def answer_source_decisions(handle: Handle, by: str = APPROVER) -> None:
    for decision in await handle.query(DiscoverPlanOrg.pending_decisions):
        if decision.id.startswith("dec:source:"):
            with suppress(WorkflowUpdateFailedError):
                await answer(handle, decision, default(decision), by)


# Approves the plan the run waits on, if any, as by. Another helper may approve the same plan
# first; the gate then refuses this one, which is fine.
async def approve_waiting_plan(handle: Handle, by: str = APPROVER) -> None:
    waiting_plan = await handle.query(DiscoverPlanOrg.pending_plan)
    if waiting_plan is None or by in waiting_plan.approved_by:
        return
    update = ApprovePlan(manifest_hash=waiting_plan.manifest_hash, approver=by,
                         acknowledged=waiting_plan.acknowledge)  # fmt: skip
    with suppress(WorkflowUpdateFailedError):
        await handle.execute_update(DiscoverPlanOrg.approve_plan, update)


async def pending(handle: Handle, decided: int = 0) -> tuple[Decision, ...]:
    for _ in range(300):
        decisions = await handle.query(DiscoverPlanOrg.pending_decisions)
        if decisions:
            return decisions
        await asyncio.sleep(0.1)
    raise AssertionError(f"no decision was asked after {decided} answers")


async def topology_question(runs: PostgresRunStore, run: RunInput) -> TopologyQuestion:
    stored = await runs.find_output(run.tenant, run.run_id, TOPOLOGY_AGENT, ORG_KEY)
    assert stored is not None, "no topology proposal was stored"
    return TopologyQuestion.model_validate(stored)


# Answers the topology decision, then the decision for each project the proposal names, by
# project name in choices; each answer is the default unless choices or topology names it. Then
# the foundation decision that follows, with the choice foundation names, unless it is None,
# and then the org plan's decisions (ADR-045), approved.
async def decide_topology(
    handle: Handle,
    runs: PostgresRunStore,
    run: RunInput,
    choices: Mapping[str, str] | None = None,
    topology: str | None = None,
    foundation: str | None = SKIP,
    by: str = APPROVER,
) -> TopologyQuestion:
    (asked,) = await waiting(handle, [TOPOLOGY_DECISION])
    question = await topology_question(runs, run)
    await answer(handle, asked, topology or default(asked), by)
    names = {
        f"{TOPOLOGY_DECISION}:project:{question.project(e.project).id}": e.project
        for e in question.proposal.exceptions
    }
    for decision in await waiting(handle, names) if names else ():
        choice = (choices or {}).get(names[decision.id]) or default(decision)
        await answer(handle, decision, choice, by)
    if foundation is not None:
        await decide_foundation(handle, foundation, by)
        await decide_domains(handle, by=by)
    return question


# The hierarchy decision, then each proposed skip: kept unless skips names it, by target.
async def decide_domains(
    handle: Handle,
    hierarchy: str = APPROVE,
    skips: Mapping[str, str] | None = None,
    by: str = APPROVER,
) -> list[Decision]:
    (asked,) = await waiting(handle, [DOMAIN_DECISION])
    prefix = f"{DOMAIN_DECISION}:skip:"
    found = [d for d in await handle.query(DiscoverPlanOrg.pending_decisions)
             if d.id.startswith(prefix)]  # fmt: skip
    for decision in found:
        target = decision.id.removeprefix(prefix).split(":", 1)[1]
        await answer(handle, decision, (skips or {}).get(target) or default(decision), by)
    await answer(handle, asked, hierarchy, by)
    return [asked, *found]


# The foundation decision, asked when the check plans any write; the rig's target starts with
# writes to plan, so a run always asks it.
async def decide_foundation(handle: Handle, choice: str = SKIP, by: str = APPROVER) -> Decision:
    (asked,) = await waiting(handle, [FOUNDATION_DECISION])
    await answer(handle, asked, choice, by)
    return asked


# The answers to discovery's own decisions, without the topology, foundation and org plan
# answers.
# The answers a test gave: not the plan's, nor those the rig gives itself (the run's opening
# decisions, and each disabled source's default, ADR-070).
def discovery_answers(result: DiscoveryResult) -> tuple[HumanAnswer, ...]:
    before = (TOPOLOGY_DECISION, FOUNDATION_DECISION, DOMAIN_DECISION, "dec:source:")
    return tuple(a for a in result.answers if a.kind != "plan" and not a.key.startswith(before))


def default(decision: Decision) -> str:
    assert decision.default is not None, f"{decision.id} has no default"
    return decision.default


# The decisions with these ids, once all of them are pending.
# A query's answer once it has one, such as a validation's scenario once it is prepared.
async def eventually[T](probe: Callable[[], Awaitable[T | None]]) -> T:
    for _ in range(300):
        found = await probe()
        if found is not None:
            return found
        await asyncio.sleep(0.1)
    raise AssertionError("the answer never came")


async def waiting(handle: Handle, ids: Collection[str]) -> list[Decision]:
    for _ in range(300):
        found = {d.id: d for d in await handle.query(DiscoverPlanOrg.pending_decisions)}
        if all(i in found for i in ids):
            return [found[i] for i in ids]
        await asyncio.sleep(0.1)
    raise AssertionError(f"{', '.join(ids)} were never all pending")


async def answer(
    handle: Handle, decision: Decision, choice: str, by: str = APPROVER, reason: str | None = None
) -> HumanAnswer:
    update = AnswerDecision(decision_id=decision.id, choice=choice, by=by, reason=reason)
    return await handle.execute_update(DiscoverPlanOrg.answer_decision, update)


# Answers every decision the run asks with its default until it ends, and returns the result
# with the decisions asked. A full-pack run asks unknowns, mappings and identities (ADR-050 to
# ADR-053) after discovery.
async def settle(
    handle: Handle,
    by: str = APPROVER,
    seconds: int = DISCOVER_SECONDS,
    choose: Callable[[Decision], str] = default,
) -> tuple[DiscoveryResult, list[Decision]]:
    asked: dict[str, Decision] = {}
    for _ in range(seconds * 10):
        description = await handle.describe()
        if description.status != WorkflowExecutionStatus.RUNNING:
            return await handle.result(), list(asked.values())
        for decision in await handle.query(DiscoverPlanOrg.pending_decisions):
            if decision.id not in asked:
                asked[decision.id] = decision
                # The rig's watcher answers source choices too; whichever comes second is
                # refused as already answered (ADR-070).
                with (
                    suppress(WorkflowUpdateFailedError)
                    if decision.id.startswith("dec:source:")
                    else nullcontext()
                ):
                    await answer(handle, decision, choose(decision), by)
        await approve_waiting_plan(handle, by)
        await asyncio.sleep(0.1)
    raise AssertionError(f"the run did not end in {seconds} s")


# Doc 10, 12.2 (ADR-068): a full run whose plan is approved, and an execution of its teams.
async def approved_run(r: Rig) -> DiscoveryResult:
    result, _ = await settle(await r.begin(run_input()))
    assert result.plan is not None
    assert result.plan_approval is not None
    assert result.plan_approval.outcome == "approved"
    return result


def execute_input(r: Rig, result: DiscoveryResult, **changes: Any) -> ExecuteInput:
    assert result.plan is not None
    fields = seed_input(r).model_dump(exclude={"workflow_id", "run_id", "pack"})
    return ExecuteInput.model_validate({
        **fields, "run_id": result.run_id, "pack": r.deps.pack.ref,
        "manifest_hash": result.plan.manifest_hash, "workflow_id": f"exec-{result.run_id}",
        "entities": ("identity.team",), "batch_size": 5,
        "bulk": {"total_seconds": 120, "heartbeat_seconds": 10, "poll_seconds": 1}, **changes,
    })  # fmt: skip
