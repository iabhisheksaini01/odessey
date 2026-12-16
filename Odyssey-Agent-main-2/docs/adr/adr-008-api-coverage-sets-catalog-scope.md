# ADR-008: The API coverage map sets the canonical catalog's scope

## Status
Accepted

## Context
The canonical catalog started with the first slice: identity, access, project and code, 19 types.
The Azure DevOps 7.2 REST reference has 44 areas and 372 resource groups. Several areas are not in
the doc 10 catalog at all: Advanced Security, classic Release, TFVC, Security Roles, Token Admin
and Tokens. Without a record of every group, an area can be missed without anyone noticing until
a customer's org uses it.

## Decision
- **One record.** `skills/providers/azure-devops/api-coverage.yaml` classifies every group in
  `api-snapshot.json` with a domain, a handling (entity, evidence, bulk, gei, not_needed, gap),
  the source access it needs (none, read, read_and_cutover) and the canonical types it feeds.
  `not_needed` and `gap` need a reason. A unit test fails when a group is unclassified or stale,
  or names a type that is missing from the catalog or belongs to another domain.
- **Refresh.** `scripts/refresh_ado_api_snapshot.py` rewrites the snapshot from the published
  table of contents. A group the docs add fails the test until someone classifies it.
- **Catalog growth.** Canonical types are added domain by domain, in the phase that first reads the
  domain. A domain counts as built once the catalog has a type for it; from then on every entity
  group in that domain must name its types. Every catalog type is either read from a group or
  listed under `derived` with the engine that computes it.
- **New areas.**
  - Advanced Security: enablement at org, project and repository level is a governance entity.
    Alerts and dismissals are a gap; GitHub code scanning and secret scanning rescan.
  - Classic Release: CI/CD entities; definitions are disabled at cutover, release history is
    archived as bulk data.
  - TFVC: a gap, not in the POC. It is read so the inventory flags projects that use it. History
    needs a conversion to Git before GEI can move it.
  - Security Roles: role assignments on pipeline resources belong to CI/CD (doc 7, domain 6), not
    to repository access.
  - Token Admin and Tokens: evidence only. Token Admin needs an Entra admin token, so under PAT
    auth it is a checklist item (doc 10). Tokens lists only the caller's own tokens.
- **GEI scope.** Only what GitHub's importer documents counts as `gei`: git source, pull requests,
  their user history, work item links, attachments and branch policies. Pull request labels,
  properties and statuses are gaps until a live migration shows otherwise.

## Consequences
- Scope is reviewable data. Changing what the platform migrates is a diff to one YAML file.
- Unbuilt domains may hold entity groups with no types yet; the test tightens when their first
  type lands.
- A GitHub-side coverage map, for target reads and writes, is still to be written.
