import asyncio
import gzip
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from botocore.exceptions import BotoCoreError, ClientError
from urmp_contracts.digest import canonical_json
from urmp_contracts.errors import LedgerExportUnavailableError, LedgerIntegrityError

from urmp_gateway.pipeline.ledger import GENESIS_HASH, LedgerReader, LedgerRow, verify_chain

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

EXPORT_PREFIX = "ledger/"
EXPORT_MEDIA_TYPE = "application/x-ndjson+gzip"
LAST_HASH_KEY = "last-row-hash"
_EXPORT_KEY = re.compile(r"^ledger/(\d{12})-(\d{12})\.jsonl\.gz$")


# Zero-padded, so keys sort in id order.
def export_key(first_id: int, last_id: int) -> str:
    return f"{EXPORT_PREFIX}{first_id:012d}-{last_id:012d}.jsonl.gz"


@dataclass(frozen=True, slots=True)
class ExportLock:
    mode: Literal["GOVERNANCE", "COMPLIANCE"]
    retention: timedelta

    def __post_init__(self) -> None:
        if self.retention <= timedelta(0):
            raise ValueError("export lock retention must be positive")


@dataclass(frozen=True, slots=True)
class ExportedBatch:
    key: str
    first_id: int
    last_id: int
    last_row_hash: str


def _store_error(error: Exception) -> LedgerExportUnavailableError:
    return LedgerExportUnavailableError(f"ledger export store unavailable ({type(error).__name__})")


# The nightly ledger export (doc 10, 2.9; ADR-019). The bucket is the record of what has been
# exported: each run continues from the last exported row, checks that the new rows chain on
# from it, and writes them as one locked object per batch that is never overwritten.
@dataclass(frozen=True, slots=True)
class LedgerExporter:
    ledger: LedgerReader
    client: "S3Client" = field(repr=False)
    bucket: str
    lock: ExportLock
    clock: Callable[[], datetime]
    batch_size: int = 50_000

    async def export(self) -> list[ExportedBatch]:
        last_id, last_hash = await self._last_export()
        batches: list[ExportedBatch] = []
        while rows := await self.ledger.read(after=last_id, limit=self.batch_size):
            problems = verify_chain(rows, after_id=last_id, after_hash=last_hash)
            if problems:
                raise LedgerIntegrityError("; ".join(problems))
            batch = await self._write(rows)
            batches.append(batch)
            last_id, last_hash = batch.last_id, batch.last_row_hash
        return batches

    async def _last_export(self) -> tuple[int, str]:
        ranges = sorted(await self._exported_ranges())
        expected = 1
        for first, last in ranges:
            if first != expected:
                raise LedgerIntegrityError(f"ledger exports are not contiguous at row {first}")
            expected = last + 1
        if not ranges:
            return 0, GENESIS_HASH
        first, last = ranges[-1]
        return last, await self._last_hash(export_key(first, last))

    async def _exported_ranges(self) -> list[tuple[int, int]]:
        ranges: list[tuple[int, int]] = []
        params: dict[str, Any] = {"Bucket": self.bucket, "Prefix": EXPORT_PREFIX}
        while True:
            page = await self._call(self.client.list_objects_v2, **params)
            for item in page.get("Contents", []):
                match = _EXPORT_KEY.match(item.get("Key", ""))
                if match:
                    ranges.append((int(match[1]), int(match[2])))
            if not page.get("IsTruncated"):
                return ranges
            params["ContinuationToken"] = page["NextContinuationToken"]

    async def _last_hash(self, key: str) -> str:
        head = await self._call(self.client.head_object, Bucket=self.bucket, Key=key)
        value = head.get("Metadata", {}).get(LAST_HASH_KEY)
        if not value:
            raise LedgerIntegrityError(f"{key} has no {LAST_HASH_KEY}")
        return str(value)

    async def _write(self, rows: list[LedgerRow]) -> ExportedBatch:
        last = rows[-1]
        batch = ExportedBatch(export_key(rows[0].ledger_id, last.ledger_id), rows[0].ledger_id,
                              last.ledger_id, last.row_hash)  # fmt: skip
        body = gzip.compress(b"".join(canonical_json(r.record()) + b"\n" for r in rows), mtime=0)
        try:
            await asyncio.to_thread(
                self.client.put_object,
                Bucket=self.bucket,
                Key=batch.key,
                Body=body,
                ContentType=EXPORT_MEDIA_TYPE,
                Metadata={LAST_HASH_KEY: last.row_hash},
                ObjectLockMode=self.lock.mode,
                ObjectLockRetainUntilDate=self.clock() + self.lock.retention,
                ChecksumAlgorithm="SHA256",
                IfNoneMatch="*",
            )
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != "PreconditionFailed":
                raise _store_error(error) from None
            # Another export wrote this key after we listed: fine if it holds the same rows.
            if await self._last_hash(batch.key) != last.row_hash:
                raise LedgerIntegrityError(f"{batch.key} already holds other rows") from None
        except BotoCoreError as error:
            raise _store_error(error) from None
        return batch

    @staticmethod
    async def _call(method: Callable[..., Any], **kwargs: Any) -> Any:
        try:
            return await asyncio.to_thread(method, **kwargs)
        except (BotoCoreError, ClientError) as error:
            raise _store_error(error) from None
