import gzip
import json
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any, cast

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from gateway_fakes import NOW
from urmp_contracts.errors import LedgerExportUnavailableError, LedgerIntegrityError
from urmp_gateway.pipeline.ledger import (
    GENESIS_HASH,
    InMemoryLedger,
    LedgerEntry,
    LedgerRow,
    verify_chain,
)
from urmp_gateway.storage.ledger_export import (
    EXPORT_MEDIA_TYPE,
    ExportLock,
    LedgerExporter,
    export_key,
)

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

pytestmark = pytest.mark.unit

BUCKET = "contoso-poc-receipts"
LOCK = ExportLock(mode="COMPLIANCE", retention=timedelta(days=400))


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
        provider_status=None,
        latency_ms=1,
        artifact_ref=None,
    )


def client_error(code: str, status: int) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": f"{code} ({status})"}}, "Op")


# Behaves like S3 with Object Lock as far as the exporter can see: conditional puts, user
# metadata, and listing in pages.
class FakeS3:
    def __init__(self, page_size: int = 2) -> None:
        self.objects: dict[str, dict[str, Any]] = {}
        self.page_size = page_size
        self.failure: Exception | None = None
        self.unlisted: set[str] = set()
        self.puts = 0

    def put_object(self, **kwargs: Any) -> dict[str, Any]:
        if self.failure is not None:
            raise self.failure
        if kwargs.get("IfNoneMatch") == "*" and kwargs["Key"] in self.objects:
            raise client_error("PreconditionFailed", 412)
        self.puts += 1
        self.objects[kwargs["Key"]] = kwargs
        return {}

    def head_object(self, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        if Key not in self.objects:
            raise client_error("404", 404)
        return {"Metadata": dict(self.objects[Key].get("Metadata", {}))}

    def list_objects_v2(self, **kwargs: Any) -> dict[str, Any]:
        keys = sorted(
            k for k in self.objects if k.startswith(kwargs["Prefix"]) and k not in self.unlisted
        )
        start = int(kwargs.get("ContinuationToken", "0"))
        page = keys[start : start + self.page_size]
        more = start + self.page_size < len(keys)
        response: dict[str, Any] = {
            "Contents": [{"Key": k} for k in page],
            "IsTruncated": more,
        }
        if more:
            response["NextContinuationToken"] = str(start + self.page_size)
        return response


class Harness:
    def __init__(self, batch_size: int = 1000) -> None:
        self.ledger = InMemoryLedger()
        self.s3 = FakeS3()
        self.exporter = LedgerExporter(
            ledger=self.ledger,
            client=cast("S3Client", self.s3),
            bucket=BUCKET,
            lock=LOCK,
            clock=lambda: NOW,
            batch_size=batch_size,
        )

    async def add(self, count: int) -> None:
        start = len(self.ledger.rows())
        for index in range(start, start + count):
            await self.ledger.append(entry(index))

    def exported(self, key: str) -> list[LedgerRow]:
        body = self.s3.objects[key]["Body"]
        return [LedgerRow.from_record(json.loads(x)) for x in gzip.decompress(body).splitlines()]


class TestFirstExport:
    async def test_all_rows_go_into_one_object(self) -> None:
        h = Harness()
        await h.add(5)
        (batch,) = await h.exporter.export()
        assert (batch.first_id, batch.last_id) == (1, 5)
        assert batch.key == "ledger/000000000001-000000000005.jsonl.gz"
        assert h.exported(batch.key) == h.ledger.rows()

    async def test_exported_rows_verify_from_genesis(self) -> None:
        h = Harness()
        await h.add(3)
        (batch,) = await h.exporter.export()
        assert verify_chain(h.exported(batch.key)) == []

    async def test_object_is_locked_and_never_overwritten(self) -> None:
        h = Harness()
        await h.add(2)
        (batch,) = await h.exporter.export()
        put = h.s3.objects[batch.key]
        assert put["Bucket"] == BUCKET
        assert put["ObjectLockMode"] == "COMPLIANCE"
        assert put["ObjectLockRetainUntilDate"] == NOW + timedelta(days=400)
        assert put["IfNoneMatch"] == "*"
        assert put["ChecksumAlgorithm"] == "SHA256"
        assert put["ContentType"] == EXPORT_MEDIA_TYPE

    async def test_object_records_the_last_row_hash(self) -> None:
        h = Harness()
        await h.add(2)
        (batch,) = await h.exporter.export()
        last = h.ledger.rows()[-1].row_hash
        assert h.s3.objects[batch.key]["Metadata"] == {"last-row-hash": last}
        assert batch.last_row_hash == last

    async def test_export_bytes_carry_no_timestamp(self) -> None:
        h = Harness()
        await h.add(1)
        (batch,) = await h.exporter.export()
        assert h.s3.objects[batch.key]["Body"][4:8] == bytes(4)

    async def test_empty_ledger_exports_nothing(self) -> None:
        h = Harness()
        assert await h.exporter.export() == []
        assert h.s3.objects == {}


class TestLaterExports:
    async def test_only_new_rows_are_exported(self) -> None:
        h = Harness()
        await h.add(3)
        await h.exporter.export()
        await h.add(2)
        (batch,) = await h.exporter.export()
        assert (batch.first_id, batch.last_id) == (4, 5)
        assert h.exported(batch.key) == h.ledger.rows()[3:]

    async def test_nothing_new_writes_nothing(self) -> None:
        h = Harness()
        await h.add(3)
        await h.exporter.export()
        assert await h.exporter.export() == []
        assert h.s3.puts == 1

    async def test_large_backlog_is_split_into_contiguous_objects(self) -> None:
        h = Harness(batch_size=2)
        await h.add(5)
        batches = await h.exporter.export()
        assert [(b.first_id, b.last_id) for b in batches] == [(1, 2), (3, 4), (5, 5)]
        rows = [row for b in batches for row in h.exported(b.key)]
        assert verify_chain(rows) == []

    async def test_existing_exports_are_found_across_list_pages(self) -> None:
        h = Harness(batch_size=1)
        await h.add(5)
        await h.exporter.export()
        await h.add(1)
        (batch,) = await h.exporter.export()
        assert (batch.first_id, batch.last_id) == (6, 6)

    async def test_other_keys_under_the_prefix_are_ignored(self) -> None:
        h = Harness()
        await h.add(1)
        h.s3.objects["ledger/README.txt"] = {"Key": "ledger/README.txt"}
        (batch,) = await h.exporter.export()
        assert batch.first_id == 1


class TestIntegrity:
    async def test_broken_chain_is_refused_and_nothing_is_written(self) -> None:
        h = Harness()
        await h.add(3)
        rows = h.ledger.rows()
        tampered = replace(rows[1], entry=replace(rows[1].entry, outcome="error:X"))
        h.ledger._rows[1] = tampered  # simulates an edit made past the database triggers
        with pytest.raises(LedgerIntegrityError, match="ledger row 2"):
            await h.exporter.export()
        assert h.s3.objects == {}

    async def test_rows_that_do_not_follow_the_last_export_are_refused(self) -> None:
        h = Harness()
        await h.add(2)
        await h.exporter.export()
        await h.add(1)
        h.ledger._rows[2] = LedgerRow.build(3, entry(9), GENESIS_HASH)
        with pytest.raises(LedgerIntegrityError, match="prev_hash does not match row 2"):
            await h.exporter.export()

    async def test_overlapping_exports_are_refused(self) -> None:
        h = Harness()
        h.s3.objects[export_key(1, 3)] = {"Metadata": {"last-row-hash": GENESIS_HASH}}
        h.s3.objects[export_key(2, 4)] = {"Metadata": {"last-row-hash": GENESIS_HASH}}
        with pytest.raises(LedgerIntegrityError, match="not contiguous at row 2"):
            await h.exporter.export()

    async def test_gap_between_exports_is_refused(self) -> None:
        h = Harness()
        h.s3.objects[export_key(1, 2)] = {"Metadata": {"last-row-hash": GENESIS_HASH}}
        h.s3.objects[export_key(4, 5)] = {"Metadata": {"last-row-hash": GENESIS_HASH}}
        with pytest.raises(LedgerIntegrityError, match="not contiguous at row 4"):
            await h.exporter.export()

    async def test_exports_must_start_at_the_first_row(self) -> None:
        h = Harness()
        h.s3.objects[export_key(2, 3)] = {"Metadata": {"last-row-hash": GENESIS_HASH}}
        with pytest.raises(LedgerIntegrityError, match="not contiguous at row 2"):
            await h.exporter.export()

    async def test_last_export_without_its_hash_is_refused(self) -> None:
        h = Harness()
        h.s3.objects[export_key(1, 2)] = {"Metadata": {}}
        with pytest.raises(LedgerIntegrityError, match="last-row-hash"):
            await h.exporter.export()


# Another exporter wrote the key after this one listed the bucket.
class TestConcurrentExports:
    async def test_same_batch_already_written_counts_as_exported(self) -> None:
        h = Harness()
        await h.add(2)
        last = h.ledger.rows()[-1].row_hash
        h.s3.objects[export_key(1, 2)] = {"Metadata": {"last-row-hash": last}}
        h.s3.unlisted.add(export_key(1, 2))
        (batch,) = await h.exporter.export()
        assert (batch.first_id, batch.last_id, batch.last_row_hash) == (1, 2, last)
        assert h.s3.puts == 0

    async def test_refused_put_is_not_taken_for_a_concurrent_export(self) -> None:
        h = Harness()
        await h.add(2)
        last = h.ledger.rows()[-1].row_hash
        h.s3.objects[export_key(1, 2)] = {"Metadata": {"last-row-hash": last}}
        h.s3.unlisted.add(export_key(1, 2))
        h.s3.failure = client_error("AccessDenied", 403)
        with pytest.raises(LedgerExportUnavailableError):
            await h.exporter.export()

    async def test_different_batch_under_the_same_key_is_refused(self) -> None:
        h = Harness()
        await h.add(2)
        h.s3.objects[export_key(1, 2)] = {"Metadata": {"last-row-hash": GENESIS_HASH}}
        h.s3.unlisted.add(export_key(1, 2))
        with pytest.raises(LedgerIntegrityError, match="already holds other rows"):
            await h.exporter.export()


class TestStoreFailures:
    @pytest.mark.parametrize(
        "failure",
        [
            client_error("SlowDown", 503),
            EndpointConnectionError(endpoint_url="http://127.0.0.1:9000"),
        ],
    )
    async def test_store_failure_is_retryable_and_unchained(self, failure: Exception) -> None:
        h = Harness()
        await h.add(1)
        h.s3.failure = failure
        with pytest.raises(LedgerExportUnavailableError) as caught:
            await h.exporter.export()
        assert caught.value.retryable
        assert caught.value.__cause__ is None
        assert caught.value.__suppress_context__


def test_retention_must_be_positive() -> None:
    with pytest.raises(ValueError, match="retention"):
        ExportLock(mode="GOVERNANCE", retention=timedelta(0))
