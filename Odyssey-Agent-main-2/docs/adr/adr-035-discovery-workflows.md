# ADR-035: Discovery workflows, the control worker and the payload rule

## Status
Accepted

Amended by [ADR-036](adr-036-retries-by-error-class.md),
[ADR-037](adr-037-human-in-the-loop.md), [ADR-038](adr-038-run-state-homes.md),
[ADR-039](adr-039-determinism-replay-and-kills.md) and [ADR-040](adr-040-provider-resolution.md).

## Context
Doc 10, 5.1 lists five workflows on two task queues, `control` and `dp-cin`:

- `WF0_Foundation`;
- `WF1_DiscoverPlanOrg`, with `DiscoverDomain` ×12 and `AgentInvocation` as children;
- `WF2_ExecuteLevels`;
- `WF_RepoCutover`;
- `WF3_TeamBoardsOptIn`.

Two rules come with the table:

- Activities are thin. They call an engine, an agent graph or a gateway tool, persist the
  results to Postgres, and return references (`EntitySetRef`, `PlanRef`, `ArtifactRef`), never
  inventories.
- Workflow inputs and outputs stay under about 100 KB.

The Phase 5 exit criterion: killing any worker at any point of WF1 resumes it without duplicate
LLM calls or duplicate tool calls, checked through the ledger.

Most of what WF1 runs after discovery does not exist yet: topology (Phase 6), mapping (8),
target snapshot and reconcile (9), and the plan (10). Of the agents only the entity agent is
built (ADR-031), and the pack has one source skill.

## Decision
- **Scope: WF1 up to discovery.** This slice builds:
  - the control worker built from the profile;
  - the payload rule;
  - `EntitySetRef` and the `entities` tables;
  - the entity extraction activity, with Postgres checkpoints;
  - `DiscoverDomain`.

  The other workflows, `dp-cin` and the later steps of WF1 come with their phases. The
  `AgentInvocation` child is not built: the only agent so far runs inside an extraction
  activity, and the first agent at WF1 level (Org Supervisor or Topology Agent) brings it.
- **Contracts** (`urmp_contracts.discovery`):
  - `RunInput`: tenant, run id, scopes and activity timeouts. Scopes come with the run until
    topology resolves them (Phase 6).
  - `DomainPlan` (Org Supervisor output, 7.2): domains with an order. Domains of one order run
    in parallel, and orders run one after another.
  - `EntityExtractionPlan` (domain supervisor output, 7.1): one `EntityInvocation` per skill
    and scope, plus skipped skills with a reason. An invocation carries the pack it was planned
    on.
  - `EntitySetRef`: an invocation's record count and digest, its source (`agent`, `fallback`
    or `extractor`), the fallback reason, the prompt version and the model alias.
  - `DomainResult` and `DiscoveryResult`: counts by source, failures and skipped skills.
  - Every payload is a reference or a count.
  - `invocation_id` is a hash of skill and scope. A retry or replay finds its checkpoint thread
    and stored set under the same id.
- **Planning until the supervisors exist** (`urmp_control.discovery`). Both plans are the
  agents' catalog fallbacks. They are flagged `fallback`, with the catalog's own words as the
  reason, and are read from the pack alone.
  - **Org plan:** every domain that has source skills for the profile's source provider, all
    in one order. The pack holds no discovery order yet.
  - **Domain plan:** each skill runs in the mode its front matter declares. `deterministic`
    runs the extractor with no model; `agentic` runs the entity agent.
    - `bulk` is skipped: bulk extraction is not built. A skill without canonical records is
      skipped too.
    - A skill with an extractor runs once per distinct value of its declared inputs. A skill
      without one gets the whole scope.
    - The volume rule that overrides a mode (7.1) needs probe counts and is not built.
- **Activities** (`urmp_control.temporal.activities`): `plan_domains`, `plan_domain`,
  `extract_entity`.
  - **Checks first:** the run's tenant and pack must be the worker's. A worker never runs a
    plan made on another pack.
  - **Who calls the gateway:** every extraction runs as the entity agent's skill-scoped
    caller, deterministic mode included. The gateway holds only `agent` callers to a skill's
    grants, so a `service` caller would get every read tool.
  - **Exactly once:** a set already stored is returned without reading again, so a retry after
    the save repeats nothing.
  - **Errors:**
    - A retryable gateway error goes through `activity_error` (ADR-023), keeping its code and
      Retry-After.
    - Other errors from the taxonomy go through `urmp_application_error`: final ones end the
      activity, retryable ones follow `ACTIVITY_RETRY_POLICY`.
- **Workflows** (`urmp_control.temporal.workflows`):
  - `WF1_DiscoverPlanOrg` plans domains, then runs one `DiscoverDomain` child per domain, order
    by order.
  - `DiscoverDomain` plans its domain, then runs every invocation in parallel. An invocation
    that fails, after its retries, becomes an `EntityFailure` with its error code. The others
    carry on.
  - Activity timeouts come from the profile through `RunInput`, so workflow code reads no
    configuration.
  - `start_discovery` uses workflow id `{tenant}.{run_id}.discover`. Starting a run that is
    still going returns it. Starting a finished run again re-reads only what was not stored.
- **Per-call checkpoints** (amends ADR-030). The agent template's `act` node now makes one tool
  call per run and saves each reply as it returns. Before, a step's calls were saved together,
  so a retry repeated the reads that had already returned. Now only the call in flight can run
  again.
  - The recursion limit is now `max_steps + max_tool_calls + 5`. Each act is one graph step.
- **Entities** (`control.entity_sets`, `control.entities`, migration 0002; doc 10, 5.4).
  - A set and its records are written in one transaction, with status `extracted`.
  - Saving the same set again writes nothing.
  - These are an `ENTITY_CONFLICT`, never an overwrite: a different set under a stored
    invocation, or an entity that differs from the stored one with the same id.
  - The same entity found by two invocations is stored once.
- **Payload rule** (`urmp_control.temporal.payloads`). A codec on the Pydantic data converter
  refuses any payload over `temporal.max_payload_bytes` (default 100000) as
  `PAYLOAD_TOO_LARGE`, without retry. What happens depends on where the payload is:
  - **Workflow input:** refused at the client before it is sent.
  - **Activity result:** fails the activity.
  - **Result of workflow code:** fails the workflow task. Temporal retries the task until the
    code is fixed, so the workflow waits rather than storing it.

  Sizes are reported, never content.
- **Control worker** (`urmp_control.temporal.worker`, `urmp-control worker --profile`):
  - The composition root. It resolves its database DSN, its token signing key and the model
    keys, then runs control migrations and checkpoint setup.
  - It builds the LLM gateway on `llm_calls`, then serves the profile's queue.
  - `urmp-control discover --profile --run-id --scope project=<name>` starts WF1 and prints the
    result.
- **Agent tokens.** The worker signs one token per extraction attempt with
  `control.caller_token_signing_key_ref`. The token lives as long as an attempt
  (`temporal.activity_attempt_seconds`, at most the token maximum of 3600). The gateway checks
  it with `gateway.caller_token_public_key_ref`.
- **Settings 6.0.0** (major).
  - **New required section `temporal`:** address, namespace, control queue, payload limit,
    attempt and total activity timeouts. An attempt must outlast `agents.wall_clock_seconds`.
  - **New required section `control`:** signing key ref and pool size.
- **Shared secret backends.** `secret_backends` moves to `urmp_secrets.resolver`, so the gateway
  and the control worker build backends with one function. The control plane now resolves
  secrets in two places: `llm/providers.py` (amends ADR-022) and the worker root.

## Consequences
- **Verified:**
  - **Integration, on the local Temporal and Postgres:**
    - deterministic and agentic discovery;
    - a blocked model ending in the flagged fallback;
    - a scope the gateway refuses, failing alone;
    - a rerun that reads nothing;
    - the tenant check;
    - a refused oversized input;
    - a replay of the recorded history on the current code;
    - the worker built from a profile.
  - **The resume test.** A read is throttled in the middle of an agent run. The retried
    activity resumes from the checkpoint: no new model call, and no repeat of the read that had
    returned. The ledger shows only the throttled call twice, and Temporal's history shows the
    retry used the gateway's code and Retry-After.
  - **Live, against the seeded org:** WF1 through the whole gateway, both built from one
    profile, finds every golden repository in every project. GET only.
- **Phase 5 exit criteria are not met.**
  - **Not tested: killing the worker process.** The test kills the activity attempt with a
    retryable error. A killed process reaches the same retry through the attempt timeout and
    resumes the same way, but no test sends SIGKILL.
  - **Not built: plan approval while workers are down.** It needs `approve_plan` (5.3) and the
    plan (Phase 10).
- **Not built:**
  - `WF0`, `WF2`, `WF_RepoCutover`, `WF3`, the `dp-cin` queue and `continue_as_new`;
  - updates, signals and queries (5.3);
  - `workflow.patched` gates (5.5);
  - replay of histories from earlier runs in CI (CI is outside POC scope).
- **Payload limits at scale.** `DiscoverDomain` receives every invocation of its domain in one
  activity result. About 600 invocations fit in 100 KB. Past that the codec refuses the plan,
  loudly. Paging the plan comes with the domain supervisor (7.1), whose plan replaces this one.
- **Two timeout constants in the worker:** the LLM HTTP client (120 s) and the gateway client
  (60 s). They move to settings if a deployment needs other values.
