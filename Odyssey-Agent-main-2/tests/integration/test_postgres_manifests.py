from collections.abc import AsyncIterator, Iterator

import pytest
from postgres_helpers import scratch_database
from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from urmp_contracts.envelopes import CallerContext, Role
from urmp_contracts.errors import ConfigError
from urmp_contracts.ids import make_operation_id
from urmp_contracts.manifests import Manifest, ManifestOperation
from urmp_contracts.runs import RunRecord
from urmp_control.storage.migrations import apply_migrations as control_migrations
from urmp_control.storage.runs import PostgresRunStore
from urmp_gateway.pipeline.authz import ApprovedOperation
from urmp_gateway.storage.manifests import PostgresApprovedManifests
from urmp_gateway.storage.migrations import apply_migrations as gateway_migrations

pytestmark = pytest.mark.integration

# Approved manifests (ADR-043): the control plane saves a manifest and records its approval; the
# gateway reads, for an execute caller, the operations of the approved manifest it names in its
# own run.
Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]
DIGEST = "sha256:" + "0" * 64
RECORD = RunRecord(
    tenant="contoso-poc",
    run_id="run_0007",
    source="azure-devops:contoso-source",
    target="github:contoso-target",
    skill_pack=f"urmp-skills@0.5.0#{DIGEST}",
    started_by="user:starter-1",
    workflow_id="contoso-poc.run_0007.discover",
)
OP = make_operation_id(run_id="run_0007", target_entity="github:contoso-target", action="baseline")
MANIFEST = Manifest(
    tenant="contoso-poc",
    run_id="run_0007",
    kind="foundation",
    operations=(
        ManifestOperation(
            operation_id=OP, tool="github.orgs.update_baseline", args_sha256="sha256:" + "a" * 64
        ),
    ),
)
HASH = MANIFEST.manifest_hash()


def worker(run_id: str = "run_0007", tenant: str = "contoso-poc") -> CallerContext:
    return CallerContext(
        run_id=run_id,
        tenant=tenant,
        principal="worker:foundation",
        role=Role.EXECUTE,
        manifest_hash=HASH,
        operation_id=make_operation_id(
            run_id=run_id, target_entity="github:contoso-target", action="baseline"
        ),
    )


@pytest.fixture
def database() -> Iterator[str]:
    with scratch_database() as conninfo:
        yield conninfo


@pytest.fixture
async def pool(database: str) -> AsyncIterator[Pool]:
    opened: Pool = AsyncConnectionPool(database, min_size=1, max_size=2, open=False)
    await opened.open()
    async with opened.connection() as conn:
        await control_migrations(conn)
        await gateway_migrations(conn)
    try:
        yield opened
    finally:
        await opened.close()


async def test_a_saved_manifest_is_found_again_unapproved(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.start(RECORD)
    await store.save_manifest(MANIFEST)
    await store.save_manifest(MANIFEST)
    assert await store.find_manifest("contoso-poc", "run_0007", HASH) == (MANIFEST, None)


async def test_the_gateway_sees_no_operations_until_the_manifest_is_approved(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.start(RECORD)
    await store.save_manifest(MANIFEST)
    gateway = PostgresApprovedManifests(pool)
    assert await gateway.operations(worker()) is None
    await store.approve_manifest("contoso-poc", "run_0007", HASH, "user:approver-1")
    assert await gateway.operations(worker()) == {
        OP: ApprovedOperation(MANIFEST.operations[0].args_sha256)
    }


async def test_the_first_approval_is_kept(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.start(RECORD)
    await store.save_manifest(MANIFEST)
    await store.approve_manifest("contoso-poc", "run_0007", HASH, "user:approver-1")
    await store.approve_manifest("contoso-poc", "run_0007", HASH, "user:approver-2")
    found = await store.find_manifest("contoso-poc", "run_0007", HASH)
    assert found is not None
    assert found[1] == "user:approver-1"


async def test_another_run_or_tenant_cannot_use_an_approved_manifest(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.start(RECORD)
    await store.save_manifest(MANIFEST)
    await store.approve_manifest("contoso-poc", "run_0007", HASH, "user:approver-1")
    gateway = PostgresApprovedManifests(pool)
    assert await gateway.operations(worker(run_id="run_0008")) is None
    assert await gateway.operations(worker(tenant="fabrikam-poc")) is None


async def test_approving_a_manifest_never_saved_is_refused(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.start(RECORD)
    with pytest.raises(ConfigError, match="no manifest"):
        await store.approve_manifest("contoso-poc", "run_0007", HASH, "user:approver-1")


async def test_a_manifest_of_a_run_never_recorded_is_refused(pool: Pool) -> None:
    with pytest.raises(ConfigError, match="never recorded"):
        await PostgresRunStore(pool).save_manifest(MANIFEST)


async def test_a_stored_manifest_is_checked_against_its_hash(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.start(RECORD)
    await store.save_manifest(MANIFEST)
    await store.approve_manifest("contoso-poc", "run_0007", HASH, "user:approver-1")
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE control.manifests SET manifest = jsonb_set(manifest, "
            "'{operations,0,args_sha256}', to_jsonb('sha256:' || repeat('b', 64)))"
        )
    assert await PostgresApprovedManifests(pool).operations(worker()) is None
