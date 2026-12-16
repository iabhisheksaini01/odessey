import gzip
import json
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from botocore.exceptions import ClientError
from gateway_fakes import NOW
from object_store_helpers import s3_client, scratch_bucket
from postgres_helpers import scratch_database
from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from urmp_gateway.pipeline.ledger import LedgerEntry, LedgerRow, verify_chain
from urmp_gateway.storage.ledger import PostgresLedger
from urmp_gateway.storage.ledger_export import ExportLock, LedgerExporter
from urmp_gateway.storage.migrations import apply_migrations

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

pytestmark = pytest.mark.integration

Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]


def entry(index: int) -> LedgerEntry:
    return LedgerEntry(
        at=NOW,
        run_id="run_0007",
        tenant="contoso-poc",
        principal="worker:wkr-1",
        role="execute",
        skill=None,
        tool=f"github.repos.t{index}",
        dry_run=False,
        operation_id=None,
        manifest_hash=None,
        args_sha256="sha256:" + "a" * 64,
        outcome="ok",
        provider_status=201,
        latency_ms=index,
        artifact_ref=None,
    )


@pytest.fixture
async def ledger() -> AsyncIterator[PostgresLedger]:
    with scratch_database() as conninfo:
        pool: Pool = AsyncConnectionPool(conninfo, min_size=1, max_size=2, open=False)
        await pool.open()
        async with pool.connection() as conn:
            await apply_migrations(conn)
        try:
            yield PostgresLedger(pool)
        finally:
            await pool.close()


@pytest.fixture
def s3() -> "S3Client":
    return s3_client()


@pytest.fixture
def bucket(s3: "S3Client") -> Iterator[str]:
    with scratch_bucket(s3, object_lock=True) as name:
        yield name


def exporter(ledger: PostgresLedger, s3: "S3Client", bucket: str) -> LedgerExporter:
    # A real clock: S3 refuses a retain-until date in the past.
    lock = ExportLock(mode="GOVERNANCE", retention=timedelta(days=1))
    return LedgerExporter(ledger=ledger, client=s3, bucket=bucket, lock=lock, clock=utc_now)


def utc_now() -> datetime:
    return datetime.now(UTC)


def exported_rows(s3: "S3Client", bucket: str, key: str) -> list[LedgerRow]:
    body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    return [LedgerRow.from_record(json.loads(x)) for x in gzip.decompress(body).splitlines()]


async def test_exports_chain_from_genesis_across_nights(
    ledger: PostgresLedger, s3: "S3Client", bucket: str
) -> None:
    for index in range(3):
        await ledger.append(entry(index))
    first = await exporter(ledger, s3, bucket).export()
    for index in range(3, 5):
        await ledger.append(entry(index))
    second = await exporter(ledger, s3, bucket).export()
    rows = [row for batch in [*first, *second] for row in exported_rows(s3, bucket, batch.key)]
    assert [r.ledger_id for r in rows] == [1, 2, 3, 4, 5]
    assert rows == await ledger.read()
    assert verify_chain(rows) == []


async def test_exported_object_is_locked(
    ledger: PostgresLedger, s3: "S3Client", bucket: str
) -> None:
    await ledger.append(entry(0))
    (batch,) = await exporter(ledger, s3, bucket).export()
    head = s3.head_object(Bucket=bucket, Key=batch.key)
    assert head["ObjectLockMode"] == "GOVERNANCE"
    assert head["ObjectLockRetainUntilDate"] > utc_now()
    with pytest.raises(ClientError, match="AccessDenied"):
        s3.delete_object(Bucket=bucket, Key=batch.key, VersionId=head["VersionId"])
