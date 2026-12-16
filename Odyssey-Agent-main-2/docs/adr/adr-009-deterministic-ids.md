# ADR-009: Deterministic entity and operation ids

## Status
Accepted

## Context
Re-runs are idempotent only if the same source object and the same planned write get the same id
every time. Doc 10 (Phase 1.3) sets two formats:
`ent:{tenant}:{provider}:{scope}:{entity}:{source_id}` and `op:{run_id}:{hash}`, where the hash is
the first 8 hex characters of a SHA-256 over the run, target and action. It does not say how
parts that contain `:` are escaped, and 8 hex characters are 32 bits: with n operations in one
run, the chance that two share an id is about n² / 2³³. That is 1% at 10,000 operations and 69% at
100,000. Two operations with one id means the second write is skipped as already done.

## Decision
- **Entity ids.** `urmp_contracts.ids.make_entity_id` builds the doc 10 format. Tenant and
  provider are slugs; the entity name is lower case, dotted or with underscores. Scope is one or
  more `/`-separated segments. Every scope segment and the source id are NFC-normalized and then
  percent-encoded, keeping only RFC 3986 unreserved characters, so no part can contain `:` or `/`.
  Case is kept as the provider returns it. `parse_entity_id` inverts it; the `EntityId` type accepts
  only this form.
- **Operation ids.** `make_operation_id` hashes the canonical JSON array
  `[run_id, target_entity, action]` (target NFC-normalized) and keeps the first **16** hex
  characters: `op:run_0007:2e380f77672e9792`. At a million operations the collision chance is
  about 3 in 100 million.
- **Canonical JSON.** `urmp_contracts.digest.canonical_json` is the only serialization used for
  hashing: sorted keys, no whitespace, UTF-8, no NaN. Plan hashes and receipts use it too.
- **Errors.** Bad parts raise `InvalidIdError` (`ID_INVALID`, not retryable). Messages name the part
  and the rule, never the value.
- **Pinned values.** Unit tests pin one entity id, one operation id and one digest, so any change
  to the formats fails a test instead of silently changing every id.

## Consequences
- Doc 10 shows 8-character operation hashes; this ADR replaces that detail.
- Scope uses names, so renaming a project or repository between runs changes the ids under it.
  The source id stays stable; reconcile matches on source ids when names change.
- Changing either format later needs a new ADR and a migration of stored ids.
