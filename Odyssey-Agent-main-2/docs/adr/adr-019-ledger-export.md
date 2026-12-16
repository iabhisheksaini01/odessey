# ADR-019: Ledger export with Object Lock

## Status
Accepted

## Context
Doc 10 (2.9) says the `tool_calls` ledger is exported nightly to S3 with Object Lock. ADR-012
built the table, its append-only triggers and the hash chain. A hash chain alone shows edits and
deletions in the middle. It does not show a deleted tail, or a chain rewritten from some row
onwards by someone who can write to the database. A locked copy outside the database bounds
both to the time since the last export.

The doc does not say:
- which bucket the export goes to;
- what the export holds;
- how a run knows where the last one stopped;
- what happens when the chain is broken;
- the lock mode or the retention period.

## Decision
- **Bucket.** Exports go to the receipts bucket (`storage.receipts_bucket`), the one doc 10
  marks for Object Lock, under `ledger/{first_id}-{last_id}.jsonl.gz`. The ids are zero-padded
  to 12 digits.
- **Contents.** Each object is gzip JSONL, one line per row:
  - the hashed content (ledger id, timestamp in UTC, every column);
  - `prev_hash` and `row_hash`.

  `LedgerRow.record()` and `from_record()` convert both ways, so anyone holding the exports can
  recompute the chain without the database. The bytes carry no gzip timestamp, so the same rows
  give the same object.
- **The bucket is the export state.** A run lists `ledger/` and parses the id ranges, which
  must run contiguously from row 1. It reads the last object's `last-row-hash` metadata and
  exports the rows after it. There is no separate state table to fall out of step.
- **Verify before writing.** New rows must chain on from the last exported row: contiguous
  ids, `prev_hash` links and recomputed `row_hash`. `verify_chain` gains an anchor
  (`after_id`, `after_hash`) and an id-continuity check. Any problem raises
  `LedgerIntegrityError` (not retryable) and nothing is written, so a broken chain is reported
  rather than preserved as if it were sound.
- **Write once.** Each put sets the following, and `ChecksumAlgorithm=SHA256` satisfies S3's
  checksum rule for locked puts:

  | Setting | Value | Why |
  |---|---|---|
  | `IfNoneMatch="*"` | always | an object is never overwritten |
  | `ObjectLockMode` and retain-until | lock mode and `clock() + retention` | the object cannot be deleted |
  | `last-row-hash` metadata | hash of the last row in the object | the next run continues from it |

  If another run wrote the same key first, the put fails its precondition. The batch then
  counts as exported when the existing object's `last-row-hash` matches. A different hash is an
  integrity error.
- **Batches.** At most 50,000 rows per object. A backlog becomes several contiguous objects in
  one run.
- **Lock settings are inputs.** `ExportLock(mode, retention)` comes from the caller. Production
  should use `COMPLIANCE`, which matches receipts (doc 10, 14.2). Tests use `GOVERNANCE` with a
  one-day retention so scratch buckets can be removed. The retention period is a team decision
  and is not fixed in code.
- **Store failures.** S3 errors become `LedgerExportUnavailableError` (retryable), not chained,
  because the request carries credentials. A failed run leaves nothing half-written, and the
  next run starts from the last complete object.
- **Reads.** `PostgresLedger.rows(after)` becomes `read(after, limit)`, matching the in-memory
  ledger's `read`. Ids are assigned under the table lock and committed in order, so a read
  never skips a row that commits later.

## Consequences
- RustFS enforces Object Lock locally. The integration test checks that deleting a locked
  version is refused.
- Nothing schedules the export yet. The nightly trigger (a Temporal schedule or a scheduled
  task) and the S3 client come with the gateway's composition root (2.11). A missed night only
  widens the window. The next run exports everything since the last object.
- An export proves what the ledger held at export time. Comparing later database rows with
  their exported copies is an audit job that does not exist yet.
- Receipts (Phase 14) reference ledger ids. `ToolResult.ledger_id` and the exported records
  give them something stable to point at.
