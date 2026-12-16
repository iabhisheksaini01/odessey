# ADR-041: Topology evidence, the Topology Agent and the topology decision

## Status
Accepted

## Context
Doc 10, 6.2: after provider resolution, a run decides how the source org maps to GitHub orgs:

- A, one org;
- B, one org per project;
- C, a hybrid.

The plan names four evidence tools:

- `ado.graph.list_memberships`, for people in more than one project;
- `ado.pipelines.list_resources`, for template repos used across projects;
- `ado.git.list_submodules`, from `.gitmodules` through the items API;
- `ado.core.list_projects`, with empty-project detection.

The Topology Agent recommends a topology from that evidence, citing ledger rows, and may name
project exceptions. A human decides the topology and each exception through a Temporal update.
Until now, a run took its scopes from the command line (`--scope`). The user chose:

- the run discovers every project the org lists, minus those a human excludes;
- deterministic tools gather and summarize, the agent proposes from the summary, and a
  rule-based fallback proposes A;
- all four evidence reads, each a GET checked on the seeded org.

What ADO showed on the seeded org (GET only):

- **Graph:** Graph lives on `vssps.dev.azure.com`, at api-version 7.1-preview.1.
  - A project's groups come from its scope descriptor (`/_apis/graph/descriptors/{project id}`),
    then `/_apis/graph/groups?scopeDescriptor=`.
  - Members come from `/_apis/graph/memberships/{descriptor}?direction=down`, direct members
    only.
  - A project's scope also lists some org groups, named `[org]\name`.
  - The descriptor prefix gives the subject type (`aad`, `msa`, `vssgp`, `svc` and others).
- **Pipelines:** `build/definitions?includeAllProperties=true` gives each definition's process
  type (2 is YAML), repository, default branch and YAML path. The YAML is read with the items API
  on the pipeline's default branch, which can differ from the repository's own default branch.
  The items API returns the raw file unless asked for `application/json`.
- **Items 404s:** `GitItemNotFoundException` means no such file. `GitRepositoryNotFoundException`
  means the repository is disabled or missing.
- **Work items:** WIQL is a POST, and the source org is GET-only. The Analytics OData endpoint
  (`analytics.dev.azure.com/{org}/{project}/_odata/v4.0-preview/WorkItems` with
  `$apply=aggregate($count as Count)`) counts them with a GET. An empty `value` means 0.
  `/$count` answers `text/html`, which the dialect refuses.
- **Empty repositories:** `size` 0 and no default branch.

Reading every project of the seeded org through the whole gateway also showed a flaw in
ADR-014. A tool call that makes many requests, such as `list_memberships` (one per group), was
refused as soon as the ADO bucket ran dry mid-call. The caller retried the whole call after the
delay, the retry spent the refill on the requests it had already made, and the call never
finished. The user chose to have the gateway wait for budget within a call, up to a bound, and to
have gathering save each project's reads so a retried activity goes on from where it was.

## Decision
- **Gateway tools:** four new ADO read tools, on the existing read budgets.

| Tool | Domain | What it returns |
|---|---|---|
| `ado.graph.list_memberships` | identity | each project group with its direct members, by descriptor and kind (user, group, service, other) |
| `ado.pipelines.list_resources` | cicd | each pipeline's repository and its YAML `resources.repositories` entries that name Azure Repos, or a problem saying why the YAML was not read |
| `ado.git.list_submodules` | code | each `.gitmodules` entry with credentials stripped from its URL, and the org, project and repository when it names Azure Repos |
| `ado.wit.count_work_items` | work tracking | the project's work item count, from Analytics |

  - The pipeline tool reads YAML only from Azure Repos and only up to 1 MB. It reads nothing
    from a classic pipeline. YAML that does not parse, or entries that lack fields, become a
    fixed `problem` message: no YAML text reaches the result.
  - The submodule tool reads `.gitmodules` from the repository's default branch. A missing file
    means no submodules, a disabled repository is `UNREADABLE`, and a missing one is
    `NOT_FOUND`. It parses https, visualstudio.com, both ssh forms and relative URLs.
  - `ado.wit.count_work_items` calls a second endpoint class, `ado.analytics`.
- **Gateway budget wait (amends ADR-014):** a provider request that finds no budget, or no
  concurrency slot, waits in the gateway for the refill when that wait fits in
  `budget_wait_seconds` (10, in `limits.yaml`). The total wait across one request's tries is
  bounded by it. A longer wait, a parked credential (`Retry-After` or a 429) and a lost Redis race
  still return `RATE_LIMITED` with the delay, as before. 10 seconds is below the control worker's
  60-second gateway timeout, and covers one analytics request (weight 5) at ADO's refill rate of
  0.6 per second.
- **Caller:** the reads run as `service:topology`, with the read role and no skill, like
  `service:resolver` (ADR-040). Every read goes through the scope allow-list and is ledgered.
- **Gathering** (`urmp_control.topology.gather_evidence`) lists the projects, then reads each
  project the same way: memberships, pipelines, repositories, submodules of each repository
  that is enabled and not empty, and the work item count.
  - A refused project list ends the step with the gateway's error.
  - Any other refused read stays in the evidence as unknown, with its error code. A result too
    large to return inline counts as unknown too (`RESULT_NOT_INLINE`).
  - A retryable error is raised for the activity's retry.
  - Each project's reads are saved once they are all made (`reads_record`). A retried activity
    lists the projects again, takes the saved projects as they were read, and reads only the
    rest, so a project is read again only when a failure or a kill came in the middle of it.
    A saved record that breaks its contract is refused, never read as unknown.
- **Summary** (`urmp_control.engines.topology.summarize`) is pure. It gives:
  - **per project:** repositories, repositories with commits, pipelines, work items, people,
    groups holding another project's group, and the reads that failed;
  - **links between projects:**
    - `pipeline_template`: pipelines using another project's repository;
    - `submodule`: in the same org only;
    - `nested_group`;
    - `shared_people`.

  People are counted, never named; descriptors stay out of the summary. Every fact and link
  cites the ledger rows behind it as `ledger:<id>`. A project is empty only when every count is
  known and zero. It is unreadable when no count is known.
- **Topology Agent:** `topology_agent@1`, on the reasoning alias, built on the agent template
  (ADR-030). The pack goes to 0.5.0.
  - It holds no gateway tool, only `submit_result`. The evidence reaches it as one untrusted
    block (`ado:topology-evidence`), since project, group and pipeline names come from the
    source (ADR-033).
  - Validators send back a ref the evidence lacks, an exception for a project it does not list,
    and `own_org` without a C recommendation. One retry, then the fallback.
  - The fallback is A. It suggests excluding each project that is empty or unreadable, with the
    reason and error codes, and cites the reads behind the links and the flagged projects.
- **Contracts** (`urmp_contracts.topology`):
  - `TopologyEvidence` is the summary.
  - `TopologyProposal` is the agent's output, exported as `topology.proposal` 1.0.0. The doc 7
    example now validates.
  - `TopologyQuestion` holds the proposal, its source (agent or fallback), the fallback reason
    and the listed projects.
  - `TopologyDecision` holds the topology, the excluded projects and, under C only, the
    projects with an org of their own.
- **WF1:** the step comes after provider resolution, behind
  `workflow.patched("topology-decision")` (ADR-039).
  - A paused run waits before it reads.
  - The `propose_topology` activity returns the stored question if there is one. Otherwise it
    gathers (or takes the stored evidence), summarizes, runs the agent, and saves the evidence
    and the question.
  - The topology becomes a decision, `dec:topology`, with options A, B and C. The recommendation
    is the default.
  - Once the topology is answered, each exception becomes a decision,
    `dec:topology:project:<project id>`. The project id is used because a project name may hold
    characters a decision id cannot. The options are `include` and `exclude`, plus `own_org`
    under C. The suggestion is the default when it is offered, otherwise `include`.
  - Approvers answer through the same update, gate and reminders as other decisions (ADR-037).
  - `record_topology` saves the decision. The run's scopes become `{"project": name}` for every
    listed project not excluded. A project with its own org is still discovered.
  - An abort while a decision waits ends the run before any plan, as a hard stop does.
  - `DiscoveryResult.topology` carries the decision.
- **Run input:** `RunInput.scopes` defaults to empty. Only runs started before this step carry
  scopes. `urmp-control discover` loses `--scope`, and `discovery_run_input` loses its scopes.
- **Storage:** migration 0006 adds `topology_evidence` and `topology_decision` (jsonb) to
  `control.runs`. A check keeps `topology` and `topology_decision` set together. Each is saved
  once: a retry gets the stored value back, and another value is a conflict. The proposal is in
  `control.agent_outputs` under `topology_agent` / `org`.
  - Migration 0007 adds `control.topology_reads`: one row per run and project, keyed by the
    project id, holding that project's reads as JSON. The first row saved for a project is kept.
    A row for a run that was never recorded is refused.
- **Departures from the plan:**
  - A fifth tool, `ado.wit.count_work_items`, uses Analytics because WIQL is a POST. Empty
    projects need the count.
  - `list_memberships` reads one project's scope and direct members only. Nested groups show up
    as members of kind `group`.
  - Only projects the proposal names get a decision of their own. A human cannot exclude a
    project the proposal does not name.
  - An exception suggests `exclude` or `own_org`, not a topology letter. The doc 7 example's
    project suggested `B` is rendered as C with that project suggested `own_org`.
  - Evidence refs are plain `ledger:<id>`, without the plan's notes in brackets. The proposal's
    reason carries those.
  - `status` is always `needs_human_decision`.
  - The manifest hash comes with the plan in Phase 10. The decision is stored and is in the run's
    result, ready for it.
  - The topology agent has no eval set yet. A live test holds the real model to its validators.
- **Recordings:**
  - `scripts/record_ado_fixtures.py --topology` records every project's evidence reads to
    `tests/fixtures/ado/topology/<project>/`, GET only.
  - Graph descriptors are aliased with their subject type kept. Group names are kept, and
    people's names and emails are replaced.
  - The replay checks each request's host.
- **Histories:** a new set, `2026-12-06-topology`, holds 27 histories. It adds three scenarios:
  C with a project in its own org, the fallback, and an abort while the topology waits. The two
  older sets, which have no topology marker, still replay.

## Consequences
- **Verified:**
  - **Live, against the seeded org (GET only):**
    - the four tools read each golden project's work item count, pipelines and groups;
    - every pipeline's YAML was read without a problem;
    - every same-org submodule names a listed project;
    - with the budget wait, the reads finished on a shared, partly spent ADO budget.
  - **Live on Gemini:**
    - the Topology Agent proposed A from the recorded evidence, excluding the empty `test1`;
    - it cited only reads that were made, with no fallback.
  - **Live WF1:**
    - resolved providers, read the topology evidence and ran the agent on Gemini;
    - took every suggestion, as doc 10 6.2 does: topology A, `test1` excluded;
    - discovered every repository of the other projects and nothing of `test1`. The test checks
      that each project the golden inventory shows empty (no branch, pipeline or work item) was
      suggested for exclusion.
  - **Integration tests cover:**
    - the decision before any plan or discovery read;
    - the scopes the decision gives;
    - an included project discovered like the rest;
    - `own_org` offered only under C;
    - an abort while waiting;
    - a restart that asks the stored proposal and reads nothing again;
    - the fallback when the model cannot be reached;
    - the approver role;
    - a 503 on a later project's read: the activity's retry reads only that project and the
      ones after it.
- **Kills:** the summary is saved once it is complete, and each project's reads before that. A
  worker killed while gathering lists the projects again and goes on from the project it was
  reading, which is within ADR-039's rule. The kill test kills once a project is saved. It checks
  that every later stretch of topology reads lists the projects once, then goes on from the start
  of the project in progress or the next one, in the order of the first pass, and that no
  topology read runs after discovery has read.
- **Test rig:**
  - The rig serves the topology recordings matched on host, path and query, because one Graph
    path serves every project.
  - A scripted Topology Agent answers topology requests and passes every other request to the
    test's model.
  - `Rig.begin` and `decide_topology` answer the topology decisions.
  - The rig can answer 503 to the first request on chosen paths, for the retried gather.
  - `control_worker` takes an `llm_transport`, as it takes a `gateway_transport`. The
    profile-built worker test serves a Gemini that refuses, so its run takes the fallback.
- **Not covered:**
  - YAML in GitHub or Bitbucket repositories, templates in other orgs, and `extends` templates
    other than `resources.repositories`;
  - groups nested more than one level;
  - variable groups, service connections and agent pools shared across projects, which the
    doc 7 example cites;
  - excluding a project the proposal does not name.
- Amends [ADR-014](adr-014-rate-budgets.md) (the gateway waits for budget within a call, up to
  a bound), [ADR-020](adr-020-ado-read-toolbox.md) (new ADO read tools and the Analytics endpoint),
  [ADR-035](adr-035-discovery-workflows.md) (the run takes no scopes; `--scope` is gone),
  [ADR-037](adr-037-human-in-the-loop.md) (topology decisions) and
  [ADR-038](adr-038-run-state-homes.md) (two run columns).
