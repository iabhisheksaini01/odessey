# ADR-043: Target foundation, approved manifests and the arguments check

## Status
Accepted

## Context
Doc 10, 6.3 sets up the target org before anything is migrated into it (WF0, non-EMU): the org
baseline (`default_repository_permission`, `members_can_create_repositories`), the custom
property schema (`ado_project`, `ado_source_url`, `urmp_managed`), the GEI user's migrator role
and a sandbox org for rule validation. These are the platform's first writes to a provider.
Until now the gateway had the write path (ADR-015, ADR-016) but no approved manifest to check a
write against: `NoApprovedManifests` refused every execute call.

GitHub's docs (read 2026-12-07):

- `PATCH /orgs/{org}` takes `default_repository_permission` (`read`, `write`, `admin`, `none`)
  and `members_can_create_repositories`, and returns the org.
- `GET`, `PUT` and `DELETE /orgs/{org}/properties/schema/{name}` act on one property. A `PUT`
  replaces the whole definition; an optional field left out falls back to its default.
- Names are letters, digits and `_ - $ #`, up to 75 characters. A select has up to 200 allowed
  values, each printable ASCII other than `"`, up to 75 characters.
- The docs do not name the App permissions these endpoints need.

The team chose (6.3 questions): checks plus approved writes; the sandbox org and the GEI user
are reported, not created, and do not block; the step runs in WF1 after the topology decision
and before discovery.

## Decision
- **Profile:** `target.baseline` (defaults `none` and `false`), `target.sandbox_org` and
  `target.gei_user` (both optional), and `target.custom_properties`: name, `value_type`,
  description and, for a select, `values_from: projects`. Property names live in the profile,
  not in code. A sandbox org must be in `gateway.allowed_scopes.github_orgs`. Settings schema
  6.4.0.
- **Tools:** `github.orgs.get_baseline` and `github.orgs.update_baseline` (`PATCH`);
  `github.custom_properties.get` and `github.custom_properties.put` (`PUT` of the whole
  definition). Each write has its natural key, its read-back of the same shape and a dry-run
  planner: create when nothing is there, nothing to do when every field the write sets already
  holds the wanted value, otherwise an update listing the fields that differ.
- **Wanted state:** a select keeps every value it already offers, in its order, and adds the
  projects the run kept in scope, sorted. Removing a value could clear it on repositories, and a
  superset is equivalent (doc 10, reconciler). A project name GitHub cannot offer is left out and
  reported. More than 200 values, or an existing property of another type, is a conflict: no
  write is planned for it. Every property is optional, has no default and is set by org actors.
- **Manifest:** `Manifest(tenant, run_id, kind="foundation", operations)`, each operation its id,
  tool and `args_sha256`, the hash of the arguments as the gateway validates them
  (`args_digest`). `manifest_hash = sha256(JCS(manifest))`. It is stored in `control.manifests`
  (migration 0008) unapproved; the approval records who and when, and the first approval is
  kept.
- **Gateway:** `PostgresApprovedManifests` reads, for an execute caller, the approved manifest it
  names in its own tenant and run, and refuses one whose stored content no longer gives its hash.
  `authorize` returns the approved `args_sha256` for the caller's operation, and the handler
  compares it with the validated arguments after the scope check: this is doc 10's body-hash
  check. A dry run needs no manifest.
- **Workflow (patched `target-foundation`):** `check_foundation` runs as `worker:foundation` in
  dry run: the baseline plan, each property's read and plan, a read of the sandbox org, and the
  GEI user from the profile. It saves the manifest when it planned any write. Then one decision,
  `dec:foundation`, answered `skip` (the default) or `apply` by an approver. Its question lists
  every change and every item left for a human; its operations and the dry runs' ledger ids go
  with it. `apply_foundation` records the approval, then sends each write as `worker:foundation`
  under the manifest hash and its operation id. The check then runs again and the result
  carries both reports (`DiscoveryResult.foundation`). An abort while the decision waits ends the
  run before any plan. A target with nothing to write asks nothing.
- **Check statuses:** `ok`, `change` (a planned write), `missing` (not there, not the platform's
  to create), `unverified` (named, not checked yet) and `conflict`. A `change` check has a
  planned write; the others are reported and do not stop the run.

## Consequences
- Verified live on 2026-12-07 against the POC org with the App installed as doc 10 lists: the
  first run planned and applied 4 writes (baseline and three properties), each sent once (ledger
  `started` then `ok`); the check after it and a second run found nothing to do. GitHub kept the
  allowed values in the order sent. So the App's permissions cover these endpoints, though the
  docs do not say which one each needs.
- GitHub leaves `default_value` out when it is null, and `allowed_values` out for a string
  property (recorded in `tests/fixtures/github/properties_schema.json`; the recorder keeps two
  items per list).
- The App's installation token belongs to the target org, so reading the sandbox org shows only
  that it exists, not that the App is installed there: an existing sandbox org is `unverified`.
  Phase 11 finds out when it first writes there.
- The GEI user's migrator role is not built: `github.migrations.grant_migrator_role` needs a user
  that exists and the GEI PAT, and neither does yet. A named user is `unverified`; none is
  `missing`.
- The check is never served from storage, unlike the steps before it: it judges the target as it
  is now. A restarted run checks again (a handful of reads) and asks again when writes remain.
- The approved arguments are fixed at check time. A property changed by hand between the check
  and the apply is replaced by the approved definition; values added in between are lost. The
  check after the apply shows the result.
- Four-eyes applies to the plan (ADR-037), not to decisions, so the principal who started the
  run may approve the foundation. The org plan (Phase 10) brings four-eyes for writes.
- Amends [ADR-016](adr-016-idempotent-writes.md) (the approved manifest store) and
  [ADR-037](adr-037-human-in-the-loop.md) (a decision that approves writes).
