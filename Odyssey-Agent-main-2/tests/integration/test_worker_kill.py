import asyncio
import itertools
import json
import os
import secrets
import signal
import socket
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from discovery_fakes import CASES, agentic_pack, repo_pack_on_disk, tenant_output
from discovery_rig import (
    APPROVER,
    WITH_DENIED,
    Handle,
    answer_source_decisions,
    approve_waiting_plan,
    decide_domains,
    decide_foundation,
    decide_topology,
    discovery_answers,
    discovery_gateway,
    pending,
    run_input,
    stop_runs,
)
from extraction_rig import REPO_SKILL
from gateway_fakes import SIGNING_KEY
from github_replay import GitHubTarget
from object_store_helpers import s3_client, scratch_bucket
from postgres_helpers import scratch_database
from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from repo_layout import REPO_ROOT
from temporalio.client import Client, WorkflowExecutionStatus, WorkflowHandle
from urmp_contracts.discovery import ActivityTimeouts, DiscoveryResult
from urmp_contracts.human import AnswerDecision
from urmp_contracts.skill_pack import SkillPack, load_skill_pack
from urmp_control.foundation import FOUNDATION_WORKER
from urmp_control.identities import IDENTITY_READER
from urmp_control.plan_dry_run import PLAN_WORKER
from urmp_control.probes import MODE_PROBE
from urmp_control.providers import RESOLVER, SCOPE_CHECK, SOURCE_REGION, TARGET_META, TARGET_ORG
from urmp_control.snapshot import SNAPSHOT_READER
from urmp_control.storage.checkpoints import checkpoint_pool, setup_checkpoints
from urmp_control.storage.migrations import apply_migrations
from urmp_control.storage.runs import PostgresRunStore
from urmp_control.temporal.activities import WINDOWS_READER
from urmp_control.temporal.payloads import data_converter
from urmp_control.temporal.worker import start_discovery
from urmp_control.temporal.workflows import APPLY, DiscoverPlanOrg
from urmp_control.topology import LIST_PROJECTS, MEMBERSHIPS, TOPOLOGY_READER
from urmp_gateway.mcp_server import mcp_app
from urmp_gateway.pipeline.ledger import GENESIS_HASH, InMemoryLedger, LedgerEntry, LedgerRow
from urmp_gateway.storage.manifests import PostgresApprovedManifests
from worker_process import KEY_ENV, READY

# Doc 10, Phase 5 exit (ADR-039): the control worker is killed with SIGKILL at points of WF1 and
# a new process takes over. The gateway runs in the test process over real HTTP, so its ledger
# outlives every worker. The user's rule: no call whose reply was saved runs again; only a call
# cut off by a kill, whose reply was not yet in the agent's checkpoint, may run once more.
pytestmark = pytest.mark.integration

Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]
WORKER = REPO_ROOT / "tests" / "worker_process.py"
TEMPORAL = "127.0.0.1:7233"
NAMESPACE = "urmp"
# Short attempts: a killed worker's activity is retried once its attempt times out.
TIMEOUTS = ActivityTimeouts(attempt_seconds=5, total_seconds=300)
# Long enough that kills land while the model is answering.
MODEL_DELAY = 0.3
PROBES = (SOURCE_REGION, TARGET_META, TARGET_ORG, SCOPE_CHECK)
# A request the dead process had sent may still reach the ledger after the kill.
SETTLE_SECONDS = 0.5
WAIT_SECONDS = 120
KEY_PEM = SIGNING_KEY.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode(
    "ascii"
)


# Where the ledger and llm_calls stood once a killed process could add nothing more.
@dataclass(frozen=True)
class Kill:
    ledger_rows: int
    llm_calls: int


@dataclass
class KillRig:
    client: Client
    queue: str
    pool: Pool
    ledger: InMemoryLedger
    config: dict[str, Any]
    target: GitHubTarget
    kills: list[Kill] = field(default_factory=list)
    process: asyncio.subprocess.Process | None = None

    async def start(self) -> None:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            str(WORKER),
            json.dumps(self.config),
            stdout=asyncio.subprocess.PIPE,
            env={**os.environ, KEY_ENV: KEY_PEM},
            start_new_session=True,
        )
        self.process = process
        assert process.stdout is not None
        line = await asyncio.wait_for(process.stdout.readline(), timeout=60)
        assert line.decode().strip() == READY, "the worker process did not start"

    async def kill(self) -> None:
        process = self.process
        assert process is not None
        os.killpg(process.pid, signal.SIGKILL)
        await process.wait()
        self.process = None
        await asyncio.sleep(SETTLE_SECONDS)
        (count,) = await self.rows("SELECT count(*) FROM control.llm_calls")
        self.kills.append(Kill(len(self.ledger.rows()), count[0]))

    async def kill_when(
        self, handle: WorkflowHandle[Any, Any], ready: Callable[[], Awaitable[bool]]
    ) -> None:
        for _ in range(WAIT_SECONDS * 50):
            if await ready():
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("the kill point was never reached")
        await self.kill()
        # The run was cut off, not finished: the next process has work to resume.
        assert (await handle.describe()).status == WorkflowExecutionStatus.RUNNING

    async def rows(self, sql: str) -> list[tuple[Any, ...]]:
        async with self.pool.connection() as conn:
            cursor = await conn.execute(sql.encode("utf-8"))
            return await cursor.fetchall()

    async def count(self, sql: str) -> int:
        ((value,),) = await self.rows(sql)
        return int(value)


@asynccontextmanager
async def served(app: Any) -> AsyncIterator[str]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_config=None, lifespan="on"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        while not server.started:
            await asyncio.sleep(0.02)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        await task
        sock.close()


@asynccontextmanager
async def kill_rig(pack: SkillPack) -> AsyncIterator[KillRig]:
    ledger = InMemoryLedger()
    target = GitHubTarget()
    with scratch_database() as dsn, scratch_bucket(s3_client()) as bucket:
        pool: Pool = AsyncConnectionPool(dsn, min_size=1, max_size=2, open=False)
        checkpoints = checkpoint_pool(dsn, max_size=2)
        await pool.open()
        await checkpoints.open()
        gw = discovery_gateway(
            pack, ledger=ledger, target=target, manifests=PostgresApprovedManifests(pool)
        )
        client = await Client.connect(
            TEMPORAL, namespace=NAMESPACE, data_converter=data_converter(100_000)
        )
        queue = f"urmp-test-{secrets.token_hex(6)}"
        rig: KillRig | None = None
        try:
            async with pool.connection() as conn:
                await apply_migrations(conn)
            await setup_checkpoints(checkpoints)
            async with served(mcp_app(gw, path="/mcp")) as url:
                config = {
                    "dsn": dsn,
                    "bucket": bucket,
                    "gateway_url": url,
                    "token_seconds": TIMEOUTS.attempt_seconds,
                    "model_delay": MODEL_DELAY,
                    "pack": str(pack.root),
                    "source_provider": REPO_SKILL.front_matter.provider,
                    "source": "azure-devops:contoso-source",
                    "target": "github:contoso-target",
                    "temporal": TEMPORAL,
                    "namespace": NAMESPACE,
                    "queue": queue,
                }
                rig = KillRig(client, queue, pool, ledger, config, target)
                await rig.start()
                yield rig
        finally:
            if rig is not None and rig.process is not None:
                with suppress(ProcessLookupError):
                    os.killpg(rig.process.pid, signal.SIGKILL)
                await rig.process.wait()
            await stop_runs(client, queue)
            await checkpoints.close()
            await pool.close()


# Calls in the order they were made, each as (thread, call): repeats of a call are allowed only
# with a kill between them, and only for the last call its thread made before that kill.
def unexplained_repeats(calls: Sequence[tuple[str, str]], kills: Sequence[int]) -> list[str]:
    problems = []
    for first, call in enumerate(calls):
        again = next((n for n in range(first + 1, len(calls)) if calls[n] == call), None)
        if again is None:
            continue
        cut = next((k for k in kills if first < k <= again), None)
        if cut is None:
            problems.append(f"{call} ran again with no kill between")
        elif any(calls[n][0] == call[0] for n in range(first + 1, cut)):
            problems.append(f"{call} ran again though a later call of its thread had returned")
    return problems


def tool_calls(rows: Sequence[LedgerRow]) -> list[tuple[str, str]]:
    # The scripted model reads each scope with the same arguments, so they name the thread.
    return [(row.entry.args_sha256, row.entry.tool) for row in rows if agent(row)]


def resolver(row: LedgerRow) -> bool:
    return row.entry.principal == RESOLVER


def topology(row: LedgerRow) -> bool:
    return row.entry.principal == TOPOLOGY_READER


def agent(row: LedgerRow) -> bool:
    return not (
        resolver(row) or topology(row) or foundation(row) or volume_probe(row) or identity(row)
        or snapshot(row)
    )  # fmt: skip


# Identity resolution reads the target's people (ADR-053), as the run's own service.
def identity(row: LedgerRow) -> bool:
    return row.entry.principal == IDENTITY_READER


# The target snapshot reads the target organization (ADR-055), the plan reads pipeline runs
# for its quiet windows (ADR-058), as the run's own services, and the dry run reads the target
# through each write's plan (ADR-059).
def snapshot(row: LedgerRow) -> bool:
    return row.entry.principal in (SNAPSHOT_READER, WINDOWS_READER, PLAN_WORKER)


def volume_probe(row: LedgerRow) -> bool:
    return row.entry.principal == MODE_PROBE


def foundation(row: LedgerRow) -> bool:
    return row.entry.principal == FOUNDATION_WORKER


# Provider resolution saves nothing until it has its answer (ADR-040), so after a kill it runs
# again from its first read; none of those replies was saved. Once a later caller has read, the
# step is stored and none of its reads runs again. calls is (made by the step, call) in order;
# expected is the step's reads in order.
def unexplained_rereads(
    calls: Sequence[tuple[bool, str]], kills: Sequence[int], expected: Sequence[str]
) -> list[str]:
    problems = []
    first_later = next((n for n, (step, _) in enumerate(calls) if not step), len(calls))
    bounds = [0, *(k for k in kills if 0 < k < len(calls)), len(calls)]
    for start, end in itertools.pairwise(bounds):
        made = [call for step, call in calls[start:end] if step]
        if made != list(expected[: len(made)]):
            problems.append(f"reads {made} did not start again from {expected[:1]}")
    late = [n for n, (step, _) in enumerate(calls) if step and n > first_later]
    if late:
        problems.append(f"{len(late)} reads ran after a later caller had read")
    return problems


def unexplained_probes(calls: Sequence[tuple[bool, str]], kills: Sequence[int]) -> list[str]:
    return unexplained_rereads(calls, kills, PROBES)


def probe_calls(rows: Sequence[LedgerRow]) -> list[tuple[bool, str]]:
    return [(resolver(row), row.entry.tool) for row in rows]


# The topology reads save each project once its reads are made (ADR-041). After a kill, the
# project list is read again and the reads go on from the start of the project in progress, or
# of the next one; no project saved before the kill is read again, and no topology read runs
# after a later caller has read. A project's reads start with its memberships.
def unexplained_topology_reads(rows: Sequence[LedgerRow], kills: Sequence[int]) -> list[str]:
    problems = []
    kept = [row for row in rows if not resolver(row)]
    first_later = next((n for n, row in enumerate(kept) if agent(row)), len(kept))
    if any(topology(row) for row in kept[first_later:]):
        problems.append("topology reads ran after a later caller had read")
    reads = [(row.entry.tool, f"{row.entry.tool}:{row.entry.args_sha256}") for row in kept]
    reads = [read for read, row in zip(reads, kept, strict=True) if topology(row)]
    cut = [sum(1 for row in rows[:kill] if topology(row)) for kill in kills]
    full = list(dict.fromkeys(key for tool, key in reads if tool != LIST_PROJECTS))
    starts = [n for n, key in enumerate(full) if key.startswith(f"{MEMBERSHIPS}:")]
    last = -1
    bounds = [0, *(k for k in cut if 0 < k < len(reads)), len(reads)]
    for start, end in itertools.pairwise(bounds):
        made = reads[start:end]
        if not made:
            continue
        if [tool for tool, _ in made].count(LIST_PROJECTS) != 1 or made[0][0] != LIST_PROJECTS:
            problems.append("a stretch of topology reads did not list the projects once first")
            continue
        keys = [key for _, key in made[1:]]
        if not keys:
            continue
        at = full.index(keys[0])
        if keys != full[at : at + len(keys)]:
            problems.append(f"topology reads from {at} left the order they were made in")
        in_progress = max((n for n in starts if n <= last), default=0)
        if at not in starts or not in_progress <= at <= last + 1:
            problems.append(f"topology reads went on from {at}, not the project in progress")
        last = at + len(keys) - 1
    return problems


@pytest.mark.parametrize(
    ("calls", "kills", "problems"),
    [
        ([("a", "x"), ("a", "y")], [], 0),
        ([("a", "x"), ("a", "x")], [1], 0),
        ([("a", "x"), ("a", "x")], [], 1),
        ([("a", "x"), ("a", "y"), ("a", "x")], [2], 1),
        ([("a", "x"), ("b", "x"), ("a", "x")], [2], 0),
        ([("a", "x"), ("a", "x"), ("a", "x")], [1], 1),
    ],
)
def test_repeats_are_explained_only_by_a_kill_after_the_last_call(
    calls: list[tuple[str, str]], kills: list[int], problems: int
) -> None:
    assert len(unexplained_repeats(calls, kills)) == problems


REG, META, ORG = SOURCE_REGION, TARGET_META, TARGET_ORG


@pytest.mark.parametrize(
    ("calls", "kills", "problems"),
    [
        ([(True, REG), (True, META), (True, ORG), (False, "a")], [], 0),
        ([(True, REG), (True, REG), (True, META), (True, ORG), (False, "a")], [1], 0),
        ([(True, REG), (True, META), (True, META), (True, ORG), (False, "a")], [2], 1),
        ([(True, REG), (True, META), (True, ORG), (True, REG), (False, "a")], [], 1),
        ([(True, REG), (True, META), (True, ORG), (False, "a"), (True, REG)], [4], 1),
    ],
)
def test_probes_repeat_only_from_the_start_and_before_any_agent_read(
    calls: list[tuple[bool, str]], kills: list[int], problems: int
) -> None:
    assert len(unexplained_probes(calls, kills)) == problems


LIST, MEMBERS, OTHER = LIST_PROJECTS, MEMBERSHIPS, "ado.git.list_repos"


@pytest.mark.parametrize(
    ("reads", "kills", "problems"),
    [
        # Read once through, and again from the project in progress or the next one.
        ([LIST, (MEMBERS, "a"), (OTHER, "a"), (MEMBERS, "b"), (OTHER, "b")], [], 0),
        ([LIST, (MEMBERS, "a"), (OTHER, "a"), (MEMBERS, "b"), LIST, (MEMBERS, "b")], [5], 0),
        ([LIST, (MEMBERS, "a"), (OTHER, "a"), LIST, (MEMBERS, "b"), (OTHER, "b")], [4], 0),
        ([LIST, (MEMBERS, "a"), LIST, (MEMBERS, "a"), (OTHER, "a")], [3], 0),
        # A saved project read again, a resume mid-project, a repeat with no kill.
        ([LIST, (MEMBERS, "a"), (OTHER, "a"), (MEMBERS, "b"), LIST, (MEMBERS, "a")], [5], 1),
        ([LIST, (MEMBERS, "a"), (OTHER, "a"), LIST, (OTHER, "a")], [4], 1),
        ([LIST, (MEMBERS, "a"), LIST, (MEMBERS, "a")], [], 1),
    ],
)
def test_topology_reads_go_on_from_the_project_in_progress(
    reads: list[str | tuple[str, str]], kills: list[int], problems: int
) -> None:
    rows = [row("service:resolver", "p")]
    for read in reads:
        tool, args = (read, "list") if isinstance(read, str) else read
        rows.append(row(TOPOLOGY_READER, tool, args))
    rows.append(row("agent:x", "c"))
    assert len(unexplained_topology_reads(rows, kills)) == problems


def test_a_topology_read_after_a_later_caller_is_unexplained() -> None:
    rows = [row(TOPOLOGY_READER, LIST, "list"), row("agent:x", "c"), row(TOPOLOGY_READER, LIST)]
    assert unexplained_topology_reads(rows, [2]) == [
        "topology reads ran after a later caller had read"
    ]


def row(principal: str, tool: str, args: str = "sha") -> LedgerRow:
    entry = LedgerEntry(
        at=datetime.now(UTC),
        run_id="run_0001",
        tenant="contoso-poc",
        principal=principal,
        role="read",
        skill=None,
        tool=tool,
        dry_run=False,
        operation_id=None,
        manifest_hash=None,
        args_sha256=args,
        outcome="ok",
        provider_status=200,
        latency_ms=1,
        artifact_ref=None,
    )
    return LedgerRow.build(1, entry, GENESIS_HASH)


# The run's end, once an approver who did not start it approves its sealed plan (ADR-060), with
# each disabled source's safe default (ADR-070). Only called with a worker running: queries to a
# dead worker pile up in Temporal.
async def approved(handle: Handle) -> DiscoveryResult:
    while (await handle.describe()).status == WorkflowExecutionStatus.RUNNING:
        await answer_source_decisions(handle)
        await approve_waiting_plan(handle)
        await asyncio.sleep(0.5)
    result: DiscoveryResult = await handle.result()
    return result


async def test_worker_killed_at_points_of_wf1_resumes_without_repeating_saved_calls(
    tmp_path: Path,
) -> None:
    async with kill_rig(agentic_pack(tmp_path)) as k:
        run = run_input(timeouts=TIMEOUTS)
        handle = await start_discovery(k.client, k.queue, run)

        async def recorded() -> bool:
            return await k.count("SELECT count(*) FROM control.runs") == 1

        async def read() -> bool:
            return len(k.ledger.rows()) >= 1

        # A project's reads are saved; a kill now lands after it, so the next attempt goes on
        # from there.
        async def topology_read() -> bool:
            return await k.count("SELECT count(*) FROM control.topology_reads") >= 1

        # The foundation check saved its manifest; then one approved write reached the target.
        async def foundation_checked() -> bool:
            return (
                await k.count("SELECT count(*) FROM control.manifests WHERE kind = 'foundation'")
                == 1
            )

        async def foundation_written() -> bool:
            return len(k.target.writes()) >= 1

        async def agent_read() -> bool:
            return any(agent(row) for row in k.ledger.rows()[k.kills[-1].ledger_rows :])

        # Some invocation made both its reads since the last kill: a worker that lost its
        # progress would repeat the first of them though the second had returned.
        async def read_twice() -> bool:
            since = tool_calls(k.ledger.rows()[k.kills[-1].ledger_rows :])
            threads = [thread for thread, _ in since]
            return any(threads.count(t) >= 2 for t in threads)

        async def asked_again() -> bool:
            calls = await k.count("SELECT count(*) FROM control.llm_calls")
            return calls > k.kills[-1].llm_calls

        await k.kill_when(handle, recorded)
        for point in (read, topology_read):
            await k.start()
            await k.kill_when(handle, point)
        # The topology is a human's decision; the run waits for it before discovery reads.
        await k.start()
        await decide_topology(handle, PostgresRunStore(k.pool), run, foundation=None)
        await k.kill_when(handle, foundation_checked)
        await k.start()
        await decide_foundation(handle, APPLY)
        await k.kill_when(handle, foundation_written)
        await k.start()
        await decide_domains(handle)
        await k.kill_when(handle, agent_read)
        for point in (read_twice, asked_again):
            await k.start()
            await k.kill_when(handle, point)
        await k.start()
        result: DiscoveryResult = await asyncio.wait_for(approved(handle), timeout=WAIT_SECONDS)

        (code,) = result.domains
        assert (result.status, code.by_source, code.failures) == (
            "completed",
            {"agent": len(CASES)},
            (),
        )
        stored = await k.rows("SELECT record FROM control.entities ORDER BY entity_id")
        want = sorted(
            (rec for case in CASES for rec in tenant_output(case)["records"]),
            key=lambda rec: str(rec["id"]),
        )
        assert [row[0] for row in stored] == want
        rows = k.ledger.rows()
        assert {row.entry.outcome for row in rows if agent(row)} == {"ok"}
        calls = tool_calls(rows)
        # Kills counted in agent calls, which tool_calls keeps.
        agent_kills = [len(tool_calls(rows[: kill.ledger_rows])) for kill in k.kills]
        assert len(set(calls)) == 2 * len(CASES)
        assert unexplained_repeats(calls, agent_kills) == []
        # The domain plan was stored before the first agent read and its kill (ADR-044).
        assert [row.entry.outcome for row in rows if volume_probe(row)] == ["ok"] * len(CASES)
        assert {row.entry.tool for row in rows if resolver(row)} == set(PROBES)
        assert unexplained_probes(probe_calls(rows), [kill.ledger_rows for kill in k.kills]) == []
        assert any(topology(row) for row in rows)
        assert any(identity(row) for row in rows)
        assert unexplained_topology_reads(rows, [kill.ledger_rows for kill in k.kills]) == []
        # Each approved write reached the target once, whatever the kill interrupted.
        assert len(k.target.writes()) == len(set(k.target.writes())) == 3
        assert result.foundation is not None
        assert result.foundation.after is not None
        assert result.foundation.after.operations == ()
        answers = [
            (str(invocation), str(output))
            for invocation, output in await k.rows(
                "SELECT invocation_id, output_sha256 FROM control.llm_calls ORDER BY at, id"
            )
        ]
        # Two calls per entity invocation, and one each for the Topology Agent, the Org
        # Supervisor, the domain supervisor, the Target Supervisor and the Plan Reviewer.
        assert len(set(answers)) == 2 * len(CASES) + 5
        assert unexplained_repeats(answers, [kill.llm_calls for kill in k.kills]) == []


# The second exit criterion with a killed process: a decision answered while no worker runs is
# applied by the next one (ADR-037; the plan approval itself comes with Phase 10).
async def test_answer_sent_while_the_worker_process_is_dead_is_applied_by_the_next(
    tmp_path: Path,
) -> None:
    async with kill_rig(load_skill_pack(repo_pack_on_disk(tmp_path))) as k:
        run = run_input(timeouts=TIMEOUTS)
        handle = await start_discovery(k.client, k.queue, run)
        await decide_topology(handle, PostgresRunStore(k.pool), run, WITH_DENIED)
        (decision,) = await pending(handle)
        await k.kill()
        update = AnswerDecision(decision_id=decision.id, choice="exclude", by=APPROVER)
        sent = asyncio.create_task(handle.execute_update(DiscoverPlanOrg.answer_decision, update))
        await asyncio.sleep(1)
        assert not sent.done()
        await k.start()
        ack = await asyncio.wait_for(sent, timeout=WAIT_SECONDS)
        result = await asyncio.wait_for(approved(handle), timeout=WAIT_SECONDS)
        assert (result.status, discovery_answers(result)) == ("completed", (ack,))
        assert await k.rows("SELECT status FROM control.runs") == [("completed",)]
        # The run waited with nothing in flight, so no read ran twice.
        done = tool_calls([row for row in k.ledger.rows() if row.entry.outcome == "ok"])
        assert done
        assert len(done) == len(set(done))
