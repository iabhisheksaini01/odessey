# Glossary

| Word | Meaning |
|---|---|
| **ADR** | Architecture decision record, in `docs/adr/`. Code that differs from the design gets one first. |
| **agent** | A model-driven step that reads and proposes. It holds read tools only and never writes. |
| **approver** | The role that answers decisions, approves plans and starts rollbacks. |
| **bulk job** | A long read or write (a full snapshot, a GEI import) run by `urmp-gateway jobs`, stored in `gateway.bulk_jobs`. |
| **canonical model** | The provider-neutral shape of each object, in `urmp_contracts/canonical/`. All data passes through it. |
| **caller token** | The signed token every gateway call carries: who calls, in which role, for which run. |
| **catalog** | `skills/plan/catalog.yaml`: level names, class names, decision titles and option texts. |
| **checklist item** | Something the operator must do outside Odyssey (for example, grant a token a permission), then mark done. |
| **compensation** | The undo step recorded for a write when it runs; rollback uses it. |
| **decision** | A question a run asks a person, with options, evidence and a suggested answer. Id starts with `dec:`. |
| **domain** | A part of the org read together, such as identity, code or work-tracking. Azure DevOps has 12. |
| **dry run** | A gateway call that returns the exact request it would send, without sending it. |
| **emulated** | A source feature the target lacks but can imitate; it becomes a rule tested in the sandbox. |
| **entity** | One kind of object, named `<domain>.<entity>`, such as `code.repo`. Each has a skill. |
| **execution** | One run of `WF2_ExecuteLevels` over an approved plan. |
| **four eyes** | The person who started a run cannot approve its plan (ADR-060). |
| **gap** | A source feature the target has nothing like; the plan says so. |
| **gateway** | `urmp-gateway`, the MCP server that is the only door to Azure DevOps and GitHub. |
| **GEI** | GitHub Enterprise Importer, which moves repositories with their history (ADR-070). |
| **idempotency key** | Run, operation, target and arguments hash. The same write sent twice is done once. |
| **ledger** | `gateway.tool_calls`: one append-only row per tool call. |
| **level** | A stage of execution, 0 to 11. A level starts only when the one before is done. |
| **LLM gateway** | `urmp_control.llm`, the only place that calls a model: budgets, structured output, `llm_calls`. |
| **manifest** | The sealed list of every planned write, with arguments and dependencies. |
| **manifest hash** | The sha256 of the manifest. Approving means approving this hash; every write must match it. |
| **mapping** | Files in `skills/mappings/` that turn source data into the canonical model and canonical into target. |
| **operation** | One planned write: tool, arguments, level, entity, dependencies. |
| **operator** | The role that starts runs, chooses scope, answers checklists and starts executions. |
| **principal** | Who is calling: `user:…`, `agent:…`, `service:…` or `worker:…`. |
| **profile** | The YAML file that configures one environment: orgs, models, storage, roles. |
| **read-back** | Reading an object after writing it, to confirm the write took effect. |
| **reconcile** | Comparing a planned object with what is already on the target: absent, identical, equivalent, drift or conflict. |
| **rollback** | `WF2_RollbackExecution`: undoes what an execution created, highest level first. |
| **rule** | A validated, approved fix for an emulated mapping, stored in `control.rules` and reused by later runs. |
| **rule_approver** | The role that approves learned rules. |
| **run** | One `WF1_DiscoverPlanOrg` workflow: discovery, decisions, plan. Id like `run_1214090507`. |
| **sandbox org** | A separate GitHub org where rules are tested before use. |
| **scope** | What a run is allowed to move. The operator can leave objects out while `dec:scope` is open. |
| **seal** | Freezing the plan into a manifest and computing its hash. |
| **skill** | A folder in `skills/providers/` that describes one entity: `SKILL.md`, schema, tools, extractor, fixtures, evals. |
| **skill pack** | The whole `skills/` folder, pinned by version and hash on each run. |
| **story** | The plain-language account of what a run is doing, returned by `GET /api/runs/{id}`. |
| **topology** | How Azure DevOps projects map to GitHub orgs (options A, B, C). |
| **UNMAPPED** | A source item no mapping covers. It goes to the mapping agent, then to a person. |
| **wave** | A group of operations run together inside a quiet window (`skills/plan/lanes.yaml`). |
| **worker** | `urmp-control worker`, the process that runs Temporal workflows and activities. |
