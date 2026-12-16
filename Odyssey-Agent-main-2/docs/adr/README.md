# Architecture decision records

Each ADR records one decision: its context, the decision and its consequences. Number ADRs in
order, starting at 001, with no gaps. To change a decision, add a new ADR and mark the old one
`Superseded by ADR-NNN`. Don't rewrite an accepted ADR.

File name: `adr-NNN-short-title.md`. Required sections, in order: Status, Context, Decision,
Consequences. Status is one of `Proposed`, `Accepted`, `Deprecated`, `Superseded by ADR-NNN`.
`tests/unit/test_adrs.py` checks these rules.

| ADR | Decision |
|---|---|
| [ADR-001](adr-001-mcp-gateway-is-the-only-door.md) | The MCP gateway is the only door to providers |
| [ADR-002](adr-002-temporal-outside-langgraph-inside.md) | Temporal outside, LangGraph inside agent nodes |
| [ADR-003](adr-003-bedrock-via-llm-gateway.md) | AWS Bedrock behind an internal LLM gateway |
| [ADR-004](adr-004-data-by-reference.md) | Bulk data moves by reference |
| [ADR-005](adr-005-non-emu-identity-for-poc.md) | Non-EMU identity strategy for the POC |
| [ADR-006](adr-006-local-stack-images.md) | Local stack uses RustFS and a separate Temporal schema job |
| [ADR-007](adr-007-settings-and-secret-refs.md) | Settings profiles and secret references |
| [ADR-008](adr-008-api-coverage-sets-catalog-scope.md) | The API coverage map sets the canonical catalog's scope |
| [ADR-009](adr-009-deterministic-ids.md) | Deterministic entity and operation ids |
| [ADR-010](adr-010-schema-versioning.md) | Schema versions, export and compatibility |
| [ADR-011](adr-011-gateway-core.md) | Gateway core: caller tokens, authorization and the ledger |
| [ADR-012](adr-012-postgres-ledger-and-migrations.md) | Postgres ledger and gateway migrations |
| [ADR-013](adr-013-credentials-broker.md) | Gateway credentials broker |
| [ADR-014](adr-014-rate-budgets.md) | Rate budgets in Redis |
| [ADR-015](adr-015-dry-run-contract.md) | Dry-run results |
| [ADR-016](adr-016-idempotent-writes.md) | Idempotent writes and read-back |
| [ADR-017](adr-017-provider-http-client.md) | Provider HTTP client |
| [ADR-018](adr-018-response-shaping.md) | Response shaping |
| [ADR-019](adr-019-ledger-export.md) | Ledger export with Object Lock |
| [ADR-020](adr-020-ado-read-toolbox.md) | ADO read toolbox |
| [ADR-021](adr-021-mcp-server.md) | The gateway as an MCP server |
| [ADR-022](adr-022-llm-provider-adapters.md) | Provider-neutral LLM gateway with pluggable adapters |
| [ADR-023](adr-023-error-taxonomy-retries.md) | Error taxonomy, Temporal retries and escalation |
| [ADR-024](adr-024-skill-folder-contract.md) | Skill folder contract and argument limits |
| [ADR-025](adr-025-mapping-dsl.md) | Mapping DSL, engine and the first maps |
| [ADR-026](adr-026-skill-pack-loader.md) | Skill pack loader, hash, index and validation |
| [ADR-027](adr-027-agent-context.md) | Agent context from a skill, and tool binding |
| [ADR-028](adr-028-skill-coverage-and-fixture-refresh.md) | Skill coverage and fixture refresh |
| [ADR-029](adr-029-llm-gateway-bedrock-budgets-guards.md) | LLM gateway: Bedrock, budgets, guards and the llm_calls record |
| [ADR-030](adr-030-agent-template.md) | Agent template: LangGraph loop, limits, fallback and Postgres checkpoints |
| [ADR-031](adr-031-agent-catalog-and-entity-agent.md) | Agent catalog, skill extractors and the entity agent |
| [ADR-032](adr-032-prompt-registry.md) | Prompt registry: prompt files, the release lock and get_prompt |
| [ADR-033](adr-033-untrusted-content-defence.md) | Untrusted content and prompt-injection defence |
| [ADR-034](adr-034-agent-eval-harness.md) | Agent eval harness: skill eval sets, graders and the gate |
| [ADR-035](adr-035-discovery-workflows.md) | Discovery workflows, the control worker and the payload rule |
| [ADR-036](adr-036-retries-by-error-class.md) | Retries by error class: the network rule and escalation of discovery failures |
| [ADR-037](adr-037-human-in-the-loop.md) | Human in the loop: updates, signals, queries and discovery decisions |
| [ADR-038](adr-038-run-state-homes.md) | Where run state lives: runs and agent outputs |
| [ADR-039](adr-039-determinism-replay-and-kills.md) | Determinism, recorded histories and killed workers |
| [ADR-040](adr-040-provider-resolution.md) | Provider resolution and hard-stop constraints |
| [ADR-041](adr-041-topology-decision.md) | Topology evidence, the Topology Agent and the topology decision |
| [ADR-042](adr-042-llm-rate-limits.md) | Model rate limits in the LLM gateway |
| [ADR-043](adr-043-target-foundation.md) | Target foundation, approved manifests and the arguments check |
| [ADR-044](adr-044-extraction-modes.md) | Extraction modes, volume probes and bulk snapshots |
| [ADR-045](adr-045-org-plan.md) | Org plan, domain catalog and the run's story |
| [ADR-046](adr-046-identity-and-project-skills.md) | Identity and project skills, live fixture recording |
| [ADR-047](adr-047-governance-and-policy-skills.md) | Governance types, extension and policy skills, cross-entity references |
| [ADR-048](adr-048-git-permissions.md) | Git permissions (access.acl) |
| [ADR-049](adr-049-checklist-and-integrations.md) | Checklist items, integrations types and personal access tokens |
| [ADR-050](adr-050-unknown-investigator.md) | Unknown Investigator |
| [ADR-051](adr-051-mapping-at-run-time.md) | Mapping at run time |
| [ADR-052](adr-052-mapping-agent.md) | Mapping Agent |
| [ADR-053](adr-053-identity-resolution.md) | Identity resolution on a non-EMU target |
| [ADR-054](adr-054-effective-access.md) | Effective access compiled to GitHub |
| [ADR-055](adr-055-target-snapshot.md) | Target snapshot |
| [ADR-056](adr-056-target-reconciler.md) | Target-state reconciler |
| [ADR-057](adr-057-org-dag.md) | Org DAG |
| [ADR-058](adr-058-lanes-waves-windows.md) | Lanes, waves and quiet windows |
| [ADR-059](adr-059-dry-run-plan.md) | Dry run of every write |
| [ADR-060](adr-060-seal-approve-plan.md) | Seal, approve and diff the plan |
| [ADR-061](adr-061-plan-reviewer.md) | Plan Reviewer |
| [ADR-062](adr-062-approval-gate.md) | The approval gate and the plan summary |
| [ADR-063](adr-063-rule-library-storage.md) | Rule library storage |
| [ADR-064](adr-064-rule-search.md) | Rule search before the Mapping Agent |
| [ADR-065](adr-065-rule-sandbox-validation.md) | Generating rules and validating them in the sandbox |
| [ADR-066](adr-066-rule-approval-promotion.md) | Rule approval, versions, promotion and seeds |
| [ADR-067](adr-067-operation-model.md) | The operation model for execution |
| [ADR-068](adr-068-level-execution.md) | Level execution |
| [ADR-069](adr-069-governance-and-identity-executors.md) | Issue types, team maintainers and invitations with teams |
| [ADR-070](adr-070-repositories-via-gei.md) | Repositories via GitHub Enterprise Importer |
| [ADR-071](adr-071-access-executors.md) | Access at L4: team grants, direct collaborators and CODEOWNERS |
| [ADR-072](adr-072-protection-executors.md) | Protection at L5: rulesets, bypass modes and deferred checks |
| [ADR-073](adr-073-profile-for-a-client.md) | A profile for a client's orgs |
| [ADR-074](adr-074-track-a-mannequins.md) | Track A at L6: mannequin claims |
| [ADR-075](adr-075-source-token-scopes.md) | The source token's scopes, checked before discovery |
| [ADR-076](adr-076-l9-webhooks.md) | Webhooks at L9, with new secrets the platform stores |
| [ADR-077](adr-077-wikis-source.md) | Wikis, read for L8 |
| [ADR-078](adr-078-failure-handling-and-rollback.md) | Failure handling and rollback during execution |
| [ADR-079](adr-079-run-api-and-scope-selection.md) | Run API for a browser, and scope selection before the plan |
