# ADR-012: Postgres ledger and gateway migrations

## Status
Accepted

## Context
ADR-011 built the ledger hash chain on an in-memory store. Doc 10 (2.9, storage schema 3) puts
the ledger in an append-only Postgres table `tool_calls`, and Phase 2 exit criterion 5 needs
every call there on a valid chain. The doc gives the columns but not how ids and hashes are
assigned under concurrency, how the table is kept append-only, or how its schema is created and
changed.

## Decision
- **Schema.** Gateway tables live in the Postgres schema `gateway` (`gateway.tool_calls`), so
  later control-plane tables cannot collide with them.
- **Migrations.** Plain SQL files in `urmp_gateway/storage/sql/`, named `NNNN_name.sql`, numbered
  from 0001 with no gaps, shipped inside the package. `gateway.schema_migrations` records each
  applied version with a sha256 checksum of its file. A run refuses a database that has a
  version the code does not know, and a migration whose file changed after it was applied: fix
  forward with a new file. One run is one transaction, so a failing migration leaves nothing
  behind. A transaction-scoped advisory lock is taken before any DDL, so concurrent runners
  apply each migration once.
- **Ids under a table lock.** Doc 10 uses `bigserial`. A sequence hands out ids before commit,
  so two concurrent appends could both chain to the same previous row, and a rolled-back insert
  leaves a gap that looks like a deleted row. Instead, each append takes
  `LOCK TABLE ... IN EXCLUSIVE MODE`, reads the last row, and inserts `ledger_id = last + 1`
  with that row's hash as `prev_hash`. Reads are not blocked. Appends are serialized; this is
  acceptable at POC call rates and is the first thing to revisit if the ledger becomes a
  bottleneck.
- **Time comes from the gateway.** `at` has no `now()` default: the gateway's clock value is
  part of the row hash, so the database must store exactly that value. The hash uses the UTC
  ISO form, so it survives the round trip through `timestamptz`.
- **Append-only in the database.** Triggers refuse every `UPDATE`, `DELETE` and `TRUNCATE` on
  `tool_calls`, whatever the application does. A superuser can still disable the triggers; the
  hash chain detects what they change. `row_hash` is `UNIQUE`, `ledger_id` is positive, and
  `latency_ms` is required and non-negative.
- **Tests.** Integration tests run against the local stack. Each test gets a scratch database,
  created by the superuser and owned by the app role (which has no `CREATEDB`), and dropped
  afterwards.

## Consequences
- Phase 2 exit criterion 5 has an end-to-end test on Postgres: gateway calls, including denied
  and unauthenticated ones, land in `gateway.tool_calls` on a valid chain.
- The nightly export to S3 with Object Lock is not built yet; it comes with deployment.
- The `started` and completed row pair still arrives with the write path.
- Ledger appends are a single serialization point for the gateway.
