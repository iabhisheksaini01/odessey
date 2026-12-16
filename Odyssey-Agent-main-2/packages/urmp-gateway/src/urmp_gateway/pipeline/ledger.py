import asyncio
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Protocol, Self

from pydantic import JsonValue
from urmp_contracts.digest import canonical_json, sha256_digest

GENESIS_HASH = "sha256:" + "0" * 64


# One row of the append-only tool_calls ledger (doc 10, storage schema 3). Raw args are never
# stored, only their hash.
@dataclass(frozen=True, slots=True)
class LedgerEntry:
    at: datetime
    run_id: str | None
    tenant: str
    principal: str
    role: str
    skill: str | None
    tool: str
    dry_run: bool
    operation_id: str | None
    manifest_hash: str | None
    args_sha256: str
    outcome: str
    provider_status: int | None
    latency_ms: int
    artifact_ref: str | None

    def __post_init__(self) -> None:
        if self.at.tzinfo is None:
            raise ValueError("ledger timestamps must be timezone-aware")


# What a row hash covers. UTC: Postgres returns timestamps in the session time zone, and the
# hash must survive that.
def _content(ledger_id: int, entry: LedgerEntry) -> dict[str, JsonValue]:
    return {**asdict(entry), "at": entry.at.astimezone(UTC).isoformat(), "ledger_id": ledger_id}


def _row_hash(ledger_id: int, entry: LedgerEntry, prev_hash: str) -> str:
    return sha256_digest(canonical_json(_content(ledger_id, entry)) + prev_hash.encode("ascii"))


@dataclass(frozen=True, slots=True)
class LedgerRow:
    ledger_id: int
    entry: LedgerEntry
    prev_hash: str
    row_hash: str

    @classmethod
    def build(cls, ledger_id: int, entry: LedgerEntry, prev_hash: str) -> Self:
        return cls(ledger_id, entry, prev_hash, _row_hash(ledger_id, entry, prev_hash))

    # The exported form (ADR-019): the hashed content plus both hashes, so anyone holding an
    # export can recompute the chain without the database.
    def record(self) -> dict[str, JsonValue]:
        return {
            **_content(self.ledger_id, self.entry),
            "prev_hash": self.prev_hash,
            "row_hash": self.row_hash,
        }

    @classmethod
    def from_record(cls, record: dict[str, JsonValue]) -> Self:
        fields = dict(record)
        ledger_id, prev_hash, row_hash = (
            fields.pop("ledger_id"), fields.pop("prev_hash"), fields.pop("row_hash")
        )  # fmt: skip
        at = fields.pop("at")
        if not (isinstance(ledger_id, int) and isinstance(at, str)):
            raise ValueError("ledger record needs an integer ledger_id and a string at")
        # Field types are not checked here: a value of the wrong type cannot reproduce the
        # row hash, so verify_chain reports it.
        entry = LedgerEntry(at=datetime.fromisoformat(at), **fields)  # type: ignore[arg-type]
        return cls(ledger_id, entry, str(prev_hash), str(row_hash))


# Rows must run on from the anchor: the genesis hash, or the last row already verified (for
# example the last exported row).
def verify_chain(
    rows: Sequence[LedgerRow], *, after_id: int = 0, after_hash: str = GENESIS_HASH
) -> list[str]:
    problems: list[str] = []
    prev_id, prev_hash = after_id, after_hash
    for row in rows:
        if row.ledger_id != prev_id + 1:
            problems.append(f"ledger row {row.ledger_id}: expected id {prev_id + 1}")
        if row.prev_hash != prev_hash:
            after = f"row {prev_id}" if prev_id else "genesis"
            problems.append(f"ledger row {row.ledger_id}: prev_hash does not match {after}")
        if row.row_hash != _row_hash(row.ledger_id, row.entry, row.prev_hash):
            problems.append(f"ledger row {row.ledger_id}: row_hash does not match its content")
        prev_id, prev_hash = row.ledger_id, row.row_hash
    return problems


class Ledger(Protocol):
    async def append(self, entry: LedgerEntry) -> LedgerRow: ...


class LedgerReader(Protocol):
    # Rows with ledger_id > after, in id order, at most limit of them (None: all).
    async def read(self, after: int = 0, limit: int | None = None) -> list[LedgerRow]: ...


# Unit tests use this store. PostgresLedger (urmp_gateway.storage.ledger) serializes appends with
# a table lock instead of an asyncio lock; both build rows with LedgerRow.build.
class InMemoryLedger:
    def __init__(self) -> None:
        self._rows: list[LedgerRow] = []
        self._lock = asyncio.Lock()

    async def append(self, entry: LedgerEntry) -> LedgerRow:
        async with self._lock:
            prev = self._rows[-1].row_hash if self._rows else GENESIS_HASH
            row = LedgerRow.build(len(self._rows) + 1, entry, prev)
            self._rows.append(row)
            return row

    def rows(self) -> list[LedgerRow]:
        return list(self._rows)

    async def read(self, after: int = 0, limit: int | None = None) -> list[LedgerRow]:
        tail = [row for row in self._rows if row.ledger_id > after]
        return tail if limit is None else tail[:limit]
