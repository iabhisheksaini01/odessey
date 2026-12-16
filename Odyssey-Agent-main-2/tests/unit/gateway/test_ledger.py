import asyncio
import json
from dataclasses import replace
from datetime import timedelta, timezone

import pytest
from gateway_fakes import NOW
from urmp_contracts.digest import canonical_json
from urmp_gateway.pipeline.ledger import (
    GENESIS_HASH,
    InMemoryLedger,
    LedgerEntry,
    LedgerRow,
    verify_chain,
)

pytestmark = pytest.mark.unit


def entry(outcome: str = "ok", tool: str = "ado.git.get_repository") -> LedgerEntry:
    return LedgerEntry(
        at=NOW,
        run_id="run_0007",
        tenant="contoso-poc",
        principal="agent:repo_agent",
        role="read",
        skill="ado/repo.core@0.1.0",
        tool=tool,
        dry_run=False,
        operation_id=None,
        manifest_hash=None,
        args_sha256="sha256:" + "a" * 64,
        outcome=outcome,
        provider_status=None,
        latency_ms=3,
        artifact_ref=None,
    )


async def chain(count: int) -> list[LedgerRow]:
    ledger = InMemoryLedger()
    for index in range(count):
        await ledger.append(entry(tool=f"ado.git.tool_{index}"))
    return ledger.rows()


async def test_first_row_links_to_genesis() -> None:
    (row,) = await chain(1)
    assert row.ledger_id == 1
    assert row.prev_hash == GENESIS_HASH


async def test_each_row_links_to_the_one_before() -> None:
    rows = await chain(3)
    assert [r.prev_hash for r in rows[1:]] == [r.row_hash for r in rows[:-1]]


async def test_intact_chain_verifies() -> None:
    assert verify_chain(await chain(5)) == []


async def test_edited_row_is_detected() -> None:
    rows = await chain(3)
    rows[1] = replace(rows[1], entry=replace(rows[1].entry, outcome="error:AUTHZ_DENIED"))
    assert verify_chain(rows) == ["ledger row 2: row_hash does not match its content"]


async def test_deleted_row_is_detected() -> None:
    rows = await chain(3)
    del rows[1]
    assert "ledger row 3: prev_hash does not match row 1" in verify_chain(rows)


async def test_reordered_rows_are_detected() -> None:
    rows = await chain(3)
    assert verify_chain([rows[0], rows[2], rows[1]]) != []


async def test_rehashed_forgery_is_detected_by_the_next_row() -> None:
    rows = await chain(3)
    forged_entry = replace(rows[1].entry, outcome="error:AUTHZ_DENIED")
    forged = LedgerRow.build(rows[1].ledger_id, forged_entry, rows[1].prev_hash)
    assert verify_chain([rows[0], forged, rows[2]]) == [
        "ledger row 3: prev_hash does not match row 2"
    ]


async def test_concurrent_appends_keep_one_chain() -> None:
    ledger = InMemoryLedger()
    await asyncio.gather(*(ledger.append(entry(tool=f"ado.git.t{i}")) for i in range(50)))
    rows = ledger.rows()
    assert [r.ledger_id for r in rows] == list(range(1, 51))
    assert verify_chain(rows) == []


def test_row_hash_covers_the_ledger_id() -> None:
    first = LedgerRow.build(1, entry(), GENESIS_HASH)
    assert LedgerRow.build(2, entry(), GENESIS_HASH).row_hash != first.row_hash


def test_timestamps_must_be_aware() -> None:
    with pytest.raises(ValueError, match="timezone"):
        replace(entry(), at=NOW.replace(tzinfo=None))


async def test_deleted_row_with_relinked_successor_is_detected() -> None:
    rows = await chain(3)
    relinked = replace(rows[2], prev_hash=rows[0].row_hash)
    assert verify_chain([rows[0], relinked]) == [
        "ledger row 3: expected id 2",
        "ledger row 3: row_hash does not match its content",
    ]


def test_same_instant_in_another_timezone_hashes_the_same() -> None:
    india = timezone(timedelta(hours=5, minutes=30))
    shifted = replace(entry(), at=NOW.astimezone(india))
    assert LedgerRow.build(1, shifted, GENESIS_HASH).row_hash == (
        LedgerRow.build(1, entry(), GENESIS_HASH).row_hash
    )


async def test_rows_after_an_anchor_verify_against_it() -> None:
    rows = await chain(5)
    assert verify_chain(rows[3:], after_id=3, after_hash=rows[2].row_hash) == []


async def test_rows_that_do_not_follow_the_anchor_are_detected() -> None:
    rows = await chain(5)
    assert verify_chain(rows[3:], after_id=3, after_hash=rows[1].row_hash) == [
        "ledger row 4: prev_hash does not match row 3"
    ]


async def test_missing_first_rows_are_detected() -> None:
    rows = await chain(3)
    assert "ledger row 2: expected id 1" in verify_chain(rows[1:])


async def test_record_round_trips_to_the_same_row() -> None:
    (row,) = await chain(1)
    assert LedgerRow.from_record(row.record()) == row


async def test_record_is_canonical_json_with_utc_time() -> None:
    india = timezone(timedelta(hours=5, minutes=30))
    row = LedgerRow.build(1, replace(entry(), at=NOW.astimezone(india)), GENESIS_HASH)
    record = row.record()
    assert record["at"] == NOW.isoformat()
    assert json.loads(canonical_json(record)) == record


async def test_rows_read_from_records_still_verify() -> None:
    rows = await chain(4)
    assert verify_chain([LedgerRow.from_record(r.record()) for r in rows]) == []


async def test_edited_record_fails_verification() -> None:
    rows = await chain(2)
    edited = {**rows[1].record(), "outcome": "ok-but-not"}
    assert verify_chain([rows[0], LedgerRow.from_record(edited)]) == [
        "ledger row 2: row_hash does not match its content"
    ]


async def test_in_memory_rows_after_an_id_with_a_limit() -> None:
    ledger = InMemoryLedger()
    for index in range(5):
        await ledger.append(entry(tool=f"ado.git.tool_{index}"))
    assert [r.ledger_id for r in await ledger.read(after=1, limit=2)] == [2, 3]
    assert [r.ledger_id for r in await ledger.read(after=3)] == [4, 5]
