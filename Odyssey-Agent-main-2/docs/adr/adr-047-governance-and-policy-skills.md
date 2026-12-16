# ADR-047: Governance types, extension and policy skills, cross-entity references

## Status
Accepted

## Context
Batch 2 of the source skills (ADR-046) covers extensions and branch policies, two of the 16 entity
types the seeded org holds. The team chose to add push policies too, so all 17 seeded policies
are discovered: 13 branch policies and 4 push policies. The team also chose to resolve
required reviewers and build pipelines inside the extractor, not later.

Three things in the existing code did not fit discovery:
- The Phase 3 policy map (ADR-025) emits two canonical types, and needs lookup tables discovery
  did not build: canonical repositories, reviewers resolved to identities, pipeline names.
- An input no rule maps made the whole skill fail, though canonical `policy` has an `unmapped`
  rule kind for exactly that.
- Governance had no canonical types. ADR-008 requires that once a domain has types, every entity
  API group in it names its type.

## Decision
- **Governance types** (canonical, 1.0.0), each grounded in the live API's response:
  - `extension`: publisher, id, name, version, whether built in or disabled, granted scopes;
  - `advanced_security`: organization, project or repository level, enabled, enable on
    create, features;
  - `audit_stream`: consumer type and status only, since its consumer inputs hold the sink's
    credentials;
  - `notification_settings`: the default group delivery.

  Every governance entity API group names its type in `api-coverage.yaml`. Only `extension` has
  a skill so far.
- **Skills and MCP read tools:**

  | Skill | Tools |
  |---|---|
  | `governance.extension` (org-level) | `ado.extensions.list_installed` (on `extmgmt`; 7.1 answers 400, so `7.1-preview.1`) |
  | `code.repo-policy` | `ado.policy.list_configurations`, `ado.git.list_repos`, `ado.wiki.list_wikis`, `ado.policy.list_reviewers` (new), `ado.build.list_definitions` (new) |
  | `code.push-policy` | `ado.policy.list_configurations`, `ado.git.list_repos`, `ado.wiki.list_wikis` |
- **Two entities from one API:** an extractor's `records.where` holds match predicates, as in a
  map rule, and only the rows they select are the skill's.
  - `code.push-policy` keeps ADO's seven push policy type ids (product constants).
  - `code.repo-policy` keeps every other type, through a new `not_in` operator. A type no one
    knows yet is therefore recorded as a branch policy, never dropped.
  - Predicates are checked when the pack loads.
- **The policy map split** into `policy.map.yaml` (branch) and `push-policy.map.yaml`. Each keeps
  the scope and enforcement rules, because the DSL cannot share rules between files.
  - Tables are what the extractor builds from tool rows: `repositories` (raw `list_repos`
    items), `wikis_by_repository` (the project-wiki rule joins it, as the repo map does), and
    `pipelines` (joined, so `$.pipeline.name`).
  - The golden mapping tests give each policy to the map of its type, and check that every
    ADO policy type has a rule in one of the two.
- **Cross-entity references:** an extractor table may declare `principal: {kind, scope,
  source_id}`. Each row then becomes `{kind, id}`, where id is the canonical id the identity or
  group skill gives that record, built with the run's tenant and the skill's provider.
  - `ado.policy.list_reviewers` resolves each required reviewer: identities API (by id), then
    the Graph subject descriptor, then the Graph user or group. It returns the scope and origin
    id those skills use, and nothing personal.
  - A row whose kind is neither identity nor group is refused.
- **The unmapped form:** a map may declare `unmapped:`, the canonical form of an input no rule
  maps. It may read `$.signature`, and is merged over what the rules emitted.
  - The result stays UNMAPPED, for the Mapping Agent (doc 10, 8.2), and becomes a record with no
    lowering.
  - The policy map's form is a `policy` whose rule is `{kind: unmapped, source_signature}`, with
    the scope, branch and enforcement the rules found.
- **Ids:**
  - Id expressions may read the call's arguments as `$.call`, so a policy's scope is
    `$.call.project`, because ADO numbers policies per project.
  - A row that yields several records (a policy with several scopes) gives each record its
    position, `:0` and `:1`, in its source id.
- **Rows of one object:** an extractor call's `rows: $` maps a single-object response as one row
  (ADR-046).
- **Recorder:**
  - Live recordings keep ADO's policy type ids, read per project touched, as the refresh
    already did. Without that, every policy turned up unmapped.
  - The scrubber also aliases the identities API's nested person properties: Account, Mail,
    DirectoryAlias, DN, PUID and Description.
  - `code.repo` was re-recorded, so every skill's recordings are one snapshot of the org.
    Repositories had grown since Phase 3, and the rig serves one answer per request.

## Consequences
- **Verified live on 2026-12-07:** one workflow ran governance → identity → project → code and
  stored 109 records with no failure:
  - 31 extensions: 30 built in, plus the golden inventory's one marketplace extension;
  - 13 branch policies, whose two required reviewers point at the same records `identity.user`
    extracts;
  - 4 push policies: Payments' and Checkout's file-size limits on their project-wiki
    repositories (lowering `gap`), and Platform's project-wide limit and reserved names.
- **Source coverage:** 8 of the 16 golden entity types.
- **Not covered by the push policy types list:** a push policy type ADO adds later is recorded
  by the repo-policy skill as an unmapped branch policy, until its id is added to both skills'
  lists and the push map.
- **The Phase 3 map changed shape.** Its tables are now the extractor's raw rows, not canonical
  records. Phase 8 (map to canonical) can still read the stored records.
