# ADR-063: Rule library storage

## Status
Accepted

## Context
Doc 10, Phase 11 (rule library and learning loop). Every gap an agent solves becomes a validated,
approved, versioned rule, so the next migration needs less AI. 11.1 asks for three tables:
- `rules`, with `status`, `kind` and `deprecated_by`;
- `rule_embeddings (rule_id, version, embedding vector(1024), text_hash)` with an HNSW index;
- `rule_validations (rule_id, version, sandbox_run_id, scenario, result, evidence_ref)`.

11.4 adds the rules the storage has to hold to:
- a version is immutable;
- a change is a new version and a new validation;
- approval comes only after a passed validation;
- deprecation points to the successor.

What existed:
- the pack's `map.yaml` rules (ADR-025), versioned with the skill pack;
- the `embed` model alias in the profile (ADR-029), with no gateway call behind it;
- pgvector in the local Postgres image (ADR-006), installed in the `urmp` database by the
  bootstrap script.

The team chose (11.1 questions):
- storage, the store API and the embed call now; search, generation and approval in 11.2 to 11.4;
- the rules enforced by the database, not only by code;
- a fixed 1024-dimension vector;
- learned rules only in the library.

## Decision
- **Contracts** (`urmp_contracts.rules`):
  - `RuleVersion`: id (`rule:…`), version, kind, source signature, provider pair (`a->b`),
    scope (`global` or `tenant:<slug>`), emit, lowering, origin (agent, run, model, prompt
    version) and evidence. Evidence is the text the similarity search embeds: a summary of the
    construct, never personal data.
  - `StoredRule`: a version with its status, approver, successor and count of passed
    validations.
  - `RuleValidation`, `RuleEmbedding` (exactly 1024 values), `RuleNeighbour`.
  - `TRANSITIONS`: the status edges.
  - The rule schema is registered for export in 11.3, when a model first proposes one.
- **Tables** (migration `0022_rule_library.sql`, schema `control`):
  - `rules`, keyed by `(rule_id, version)`. Check constraints tie `approved_by`/`approved_at` to
    approved and deprecated states, and the successor to the deprecated state.
  - `rule_validations`, keyed by `(rule_id, version, sandbox_run_id, scenario)`.
  - `rule_embeddings`, keyed by `(rule_id, version, model)`, so a new embed model re-embeds
    without losing the old vectors. HNSW index with `vector_cosine_ops`.
  - View `rule_versions`: each rule with its count of passed validations; the store reads it.
- **The database enforces the library's rules** (triggers):
  - a rule version is never deleted;
  - its content (everything but status, approval and deprecation) never changes;
  - status moves only along pending_validation → pending_approval → approved → deprecated, or
    to rejected;
  - approval needs a passed validation of that version;
  - validations are append-only.

  A script or a bad migration hits the same refusals as the code. The store turns them into
  `ConfigError` with the database's reason.
- **Store** (`storage/rules.PostgresRuleStore`):
  - `add`: storing the same version twice is a no-op; other content under a stored version is a
    `RunConflictError`;
  - `get`, `set_status` (approval names who and when), `deprecate`, `record_validation`,
    `save_embedding` (a re-embed replaces the vector);
  - `find_by_signature`: approved rules, the tenant's own before global ones, newest version
    first;
  - `nearest`: cosine similarity over approved rules in scope, for one embed model.
    - HNSW returns its `ef_search` candidates before the scope and status filters, so a tenant's
      rule behind 40 closer rules from other tenants was dropped (reproduced by a test that
      steers the planner onto the index).
    - The search sets `hnsw.iterative_scan = strict_order` (pgvector 0.8) for its transaction.
- **Embed call** (`LlmGateway.embed`):
  - The `embed` route from the profile, with the same pacing, retries and `llm_calls` record as
    chat (`model_alias` `embed`).
  - Checks the run's USD ceiling before sending. `check_run_spend` is now shared with
    `output_allowance`.
  - Fails with `LlmOutputInvalidError` when a vector is missing or not of the asked size,
    instead of storing a vector the index cannot compare. Such a reply is still recorded with
    its cost, since the provider billed it.
  - Adapters:
    - **Gemini** `batchEmbedContents` with `outputDimensionality`.
    - **Bedrock** Titan Text Embeddings V2: one text per `InvokeModel` call, `normalize: true`.
- **Extension:**
  - The app role cannot create extensions, as on a managed database.
  - `vector` is installed by the admin step: the local bootstrap script for `urmp`, and the test
    helper for each scratch database.
  - The migration's `CREATE EXTENSION IF NOT EXISTS` is then a no-op. Without the admin step it
    fails with a clear message.

## Consequences
- **Verified:**
  - the guards, tested through the store and with raw SQL around it;
  - signature order, cosine ranking, scope and model filters, re-embedding;
  - the filtered index search;
  - the embed call through both adapters and the example profile's route.
- **Not built yet:**
  - **11.2:** search with the similarity thresholds and `found`/`candidate`/`miss`;
  - **11.3:** generation and sandbox validation;
  - **11.4:** approval, promotion to global, and the planner's warning on a deprecated rule.
  - A pending rule at the approval gate (ADR-062) still has only defer and hold.
- **Production:** whoever runs the database installs `vector` (pgvector 0.8 or later, for
  iterative scans) before the first migration.
