from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from postgres_helpers import scratch_database
from psycopg import AsyncConnection
from psycopg.errors import RaiseException
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from urmp_contracts.errors import ConfigError, ManifestMismatchError, RunConflictError
from urmp_contracts.execution import ExecOperation
from urmp_contracts.manifests import Manifest, ManifestOperation, arguments_digest
from urmp_contracts.org_dag import PlannedOp
from urmp_contracts.runs import RunRecord
from urmp_control.storage.execution import PostgresExecutionStore
from urmp_control.storage.migrations import apply_migrations
from urmp_control.storage.runs import PostgresRunStore

pytestmark = pytest.mark.integration

# Execution's operations on Postgres (doc 10, 12.1; ADR-067): stored once under their manifest,
# approved content fixed, status forward only.
Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]
DIGEST = "sha256:" + "0" * 64
RECORD = RunRecord(
    tenant="contoso-poc", run_id="run_0007", source="azure-devops:contoso-source",
    target="github:contoso-target", skill_pack=f"urmp-skills@0.5.0#{DIGEST}",
    started_by="user:starter-1", workflow_id="contoso-poc.run_0007.discover",
)  # fmt: skip
ARGS: dict[str, Any] = {"org": "contoso-target", "scope": "payments-api", "name": "[urmp] main"}
TEAM_OP, RULESET_OP = "op:run_0007:1b2e000000000000", "op:run_0007:7f3c2a19b0c4d5e6"
MANIFEST = Manifest(
    tenant="contoso-poc", run_id="run_0007", kind="foundation",
    operations=(ManifestOperation(operation_id=RULESET_OP, tool="github.rulesets.put",
                                  args_sha256=arguments_digest(ARGS)),),
)  # fmt: skip
HASH = MANIFEST.manifest_hash()


def operation(op_id: str = RULESET_OP, level: int = 5, **changes: Any) -> ExecOperation:
    raw: dict[str, Any] = {
        "tenant": "contoso-poc", "run_id": "run_0007", "operation_id": op_id,
        "manifest_hash": HASH, "level": level, "tool": "github.rulesets.put", "args": ARGS,
        "args_sha256": arguments_digest(ARGS), "body_sha256": "sha256:" + "b" * 64,
        "compensation": {"tool": "github.rulesets.delete", "args": ARGS},
    }  # fmt: skip
    return ExecOperation.model_validate({**raw, **changes})


@pytest.fixture
def database() -> Iterator[str]:
    with scratch_database() as conninfo:
        yield conninfo


@pytest.fixture
async def pool(database: str) -> AsyncIterator[Pool]:
    opened: Pool = AsyncConnectionPool(database, min_size=1, max_size=2, open=False)
    await opened.open()
    async with opened.connection() as conn:
        await apply_migrations(conn)
    runs = PostgresRunStore(opened)
    await runs.start(RECORD)
    await runs.save_manifest(MANIFEST)
    try:
        yield opened
    finally:
        await opened.close()


async def test_operations_are_read_back_by_level_as_approved(pool: Pool) -> None:
    store = PostgresExecutionStore(pool)
    await store.save([operation(), operation(TEAM_OP, level=2)])
    await store.save([operation(), operation(TEAM_OP, level=2)])
    found = await store.operations(HASH)
    assert [(o.operation_id, o.status) for o in found] == [
        (TEAM_OP, "pending"), (RULESET_OP, "pending"),
    ]  # fmt: skip
    assert found[1] == operation()


async def test_other_content_under_a_stored_operation_is_a_conflict(pool: Pool) -> None:
    store = PostgresExecutionStore(pool)
    await store.save([operation()])
    with pytest.raises(RunConflictError):
        await store.save([operation(level=4)])


async def test_status_moves_forward_and_records_what_it_ended_with(pool: Pool) -> None:
    store = PostgresExecutionStore(pool)
    await store.save([operation()])
    await store.set_status(HASH, RULESET_OP, "running")
    await store.set_status(HASH, RULESET_OP, "succeeded", output={"exists": True},
                           ledger_id="42")  # fmt: skip
    found = await store.get(HASH, RULESET_OP)
    assert found is not None
    assert (found.status, found.output, found.ledger_id) == ("succeeded", {"exists": True}, "42")
    with pytest.raises(ConfigError, match="cannot go from succeeded to running"):
        await store.set_status(HASH, RULESET_OP, "running")


async def test_a_pending_operation_cannot_succeed_without_running(pool: Pool) -> None:
    store = PostgresExecutionStore(pool)
    await store.save([operation()])
    with pytest.raises(ConfigError, match="cannot go from pending to succeeded"):
        await store.set_status(HASH, RULESET_OP, "succeeded", output={})


async def test_a_failure_needs_its_error(pool: Pool) -> None:
    store = PostgresExecutionStore(pool)
    await store.save([operation()])
    await store.set_status(HASH, RULESET_OP, "running")
    with pytest.raises(ConfigError, match="its error"):
        await store.set_status(HASH, RULESET_OP, "failed")


# Doc 10, 12.2 (ADR-068): a human may skip a failed operation.
async def test_a_failed_operation_may_be_skipped_with_why(pool: Pool) -> None:
    store = PostgresExecutionStore(pool)
    await store.save([operation()])
    await store.set_status(HASH, RULESET_OP, "running")
    await store.set_status(HASH, RULESET_OP, "failed", error="PROVIDER_REJECTED: no")
    await store.set_status(HASH, RULESET_OP, "skipped", error="skip by user:approver-1: later")
    found = await store.get(HASH, RULESET_OP)
    assert found is not None
    assert (found.status, found.error) == ("skipped", "skip by user:approver-1: later")


async def test_the_database_refuses_changed_arguments(pool: Pool) -> None:
    await PostgresExecutionStore(pool).save([operation()])
    statements = [
        ("UPDATE control.execution_operations SET args = '{}'", "approved as it is"),
        ("DELETE FROM control.execution_operations", "never deleted"),
    ]
    for sql, refusal in statements:
        async with pool.connection() as conn:
            with pytest.raises(RaiseException, match=refusal):
                await conn.execute(sql)


# The guard stops an UPDATE; a row whose arguments no longer give the approved hash (restored
# from a backup, written around the store) is still never run.
async def test_arguments_that_no_longer_match_their_hash_are_a_manifest_mismatch(
    pool: Pool,
) -> None:
    await PostgresExecutionStore(pool).save([operation()])
    async with pool.connection() as conn:
        await conn.execute("ALTER TABLE control.execution_operations DISABLE TRIGGER USER")
        await conn.execute(
            'UPDATE control.execution_operations SET args = args || \'{"name": "x"}\''
        )
    with pytest.raises(ManifestMismatchError, match="no longer matches its approved manifest"):
        await PostgresExecutionStore(pool).operations(HASH)


async def test_operations_need_a_stored_manifest(pool: Pool) -> None:
    other = operation(manifest_hash="sha256:" + "9" * 64)
    with pytest.raises(ConfigError, match="not stored"):
        await PostgresExecutionStore(pool).save([other])


# Doc 10, 12.3 (ADR-069): the objects the tenant's succeeded creates made, as the plan wanted
# them; a failed create or another kind of write made nothing of ours.
async def test_succeeded_creates_name_the_objects_they_made(pool: Pool) -> None:
    def planned(op_id: str, kind: str, slug: str, order: int) -> PlannedOp:
        return PlannedOp(operation_id=op_id, kind=kind, entity="identity.team", target=slug,
                         level=2, order=order, item={"slug": slug})  # fmt: skip

    failed_op = "op:run_0007:00000000000000ff"
    await PostgresRunStore(pool).save_plan_operations("contoso-poc", "run_0007", [
        planned(TEAM_OP, "create", "payments", 0), planned(RULESET_OP, "update", "other", 1),
        planned(failed_op, "create", "never-made", 2),
    ])  # fmt: skip
    store = PostgresExecutionStore(pool)
    await store.save([operation(TEAM_OP, level=2), operation(), operation(failed_op, level=2)])
    for op_id in (TEAM_OP, RULESET_OP, failed_op):
        await store.set_status(HASH, op_id, "running")
    for op_id in (TEAM_OP, RULESET_OP):
        await store.set_status(HASH, op_id, "succeeded", output={})
    await store.set_status(HASH, failed_op, "failed", error="PROVIDER_REJECTED: no")
    assert await store.created("contoso-poc") == [("identity.team", {"slug": "payments"})]
    assert await store.created("fabrikam-poc") == []
