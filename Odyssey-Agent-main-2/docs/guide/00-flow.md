# 00: One migration, end to end

> **What this is:** every step a migration takes, in order. For each step: what it does, who
> acts (a rule, an agent, or a person), what it stores, and what can stop it.
>
> **Code:** `packages/urmp-control/src/urmp_control/temporal/workflows.py` (WF1) and
> `execution_workflow.py` (WF2).

---

## 0. The shape

```
 START (a person: browser POST /api/runs, or CLI `urmp-control discover`)
   │
   ▼
 ── WF1  DiscoverPlanOrg ──────────────────────────────────────────────────────
   1  record the run
   2  resolve providers ............ hard stop? ─► a person accepts or stops
   3  topology ..................... how projects land on GitHub ─► a person picks
   4  target foundation ............ org settings GitHub needs ─► a person applies or skips
   5  plan domains ................. which parts of the org to read, in what order
   6  bulk snapshot ................ big entities read as one job ─► a person approves
   7  discover ..................... one child workflow per domain (DiscoverDomain)
   8  unknowns ..................... things no skill understands ─► agent investigates
   9  mappings ..................... things no rule maps ─► agent proposes
  10  identities ................... who each person is on GitHub
  11  effective access ............. ADO permissions compiled to GitHub roles
  12  target snapshot .............. read what GitHub already has
  13  reconcile .................... compare plan with GitHub: create, same, changed, taken
  14  scope (optional) ............. a person leaves things out
  15  org DAG ...................... every write, ordered by what it needs
  16  waves ........................ group the writes into batches
  17  dry run ...................... every write rehearsed; nothing sent
  18  review ....................... plan reviewer agent writes the risks
  19  gate ......................... rules still being validated wait or are deferred
  20  seal ......................... the exact list gets a hash ─► a SECOND person approves
 ──────────────────────────────────────────────────────────────────────────────
   │  approved manifest hash
   ▼
 ── WF2  ExecuteLevels ────────────────────────────────────────────────────────
  21  for each level 0..11: write, read back, record ─► a failure asks a person
 ──────────────────────────────────────────────────────────────────────────────
   │
   ▼
 END: GitHub matches the plan        (WF2_RollbackExecution undoes it if asked)
```

At every arrow marked `─►`, the run **stops and waits**. It does not time out and it does not
guess. It goes on when a person answers, through the browser or the CLI.

---

## 1. What a run carries

A run is a Temporal workflow with the id `run_<MMDDhhmmss>`. Its input is a `RunInput`
(`urmp_contracts/discovery.py`): the tenant, the source org, the target org, the profile's
settings and the pinned skill pack. The workflow keeps three things in memory:

| Field | What | Who reads it |
|---|---|---|
| `status` | `starting`, `discovering`, `waiting`, `completed`, `aborted` | `GET /api/runs/{id}` |
| `story` | one plain sentence per step, in order | the Activity view, `urmp-control explain` |
| pending decisions | the questions it waits on | `GET /api/runs/{id}/decisions` |

Everything durable goes to Postgres, in the `control` schema (see
[06-dependencies.md](06-dependencies.md)). If the worker restarts, Temporal replays the workflow
and it carries on from the same step. **It never starts a second run.**

---

## 2. Step by step

Each step below is one method on `DiscoverPlanOrg`, run as one or more Temporal activities.

### Step 1: record the run
- **Does:** writes the run row, with the skill pack's version and hash.
- **Acts:** rule.
- **Stores:** `control.runs`.

### Step 2: resolve providers
- **Does:** reads where the Azure DevOps org lives and what kind of GitHub org the target is
  (Enterprise Cloud, managed users or not, single sign-on or not).
- **Acts:** rule. A constraint that changes the plan (for example, no single sign-on) becomes a
  **hard stop**: a person accepts it or stops the run.
- **Stores:** on the run row in `control.runs`.

### Step 3: topology
- **Does:** the topology agent reads each project's evidence (repositories, pipelines, work
  items, shared people) and recommends how the org lands on GitHub: one org with a team per
  project, an org per project, or a mix.
- **Acts:** agent proposes, a person decides (`dec:topology`), and a person includes or excludes
  each project (`dec:topology:project:*`).
- **Stores:** `control.agent_outputs` and `control.topology_reads`.

### Step 4: target foundation
- **Does:** checks the GitHub org is ready: base permission, the custom properties repositories
  get tagged with, the sandbox org.
- **Acts:** rule; applying the changes is a decision (`dec:foundation`).

### Step 5: plan the domains
- **Does:** the org supervisor agent orders the discovery domains. Azure DevOps has twelve
  (`skills/providers/azure-devops/domains.yaml`): identity, governance, access, project, code,
  CI/CD, work tracking, packages, knowledge, quality, integrations, user settings. Each domain it proposes to
  skip is its own decision, so nothing is dropped quietly.
- **Acts:** agent proposes, a person approves (`dec:domains`, `dec:domains:skip:*`).

### Step 6: bulk snapshot
- **Does:** large entities are read as one bulk job instead of thousands of calls. A bulk read is
  a manifest, so a person approves it once per run (`dec:snapshot`).
- **Stores:** rows in the object store; the snapshot manifest in `control.manifests`.

### Step 7: discover
- **Does:** one child workflow (`DiscoverDomain`) per domain. Each entity is read by its skill,
  in one of three modes:

  | Mode | When | How |
  |---|---|---|
  | agentic | small volume | the entity agent reads with the skill's read tools |
  | deterministic | larger volume | the skill's `extract.yaml` reads it, no model |
  | bulk | very large | the snapshot from step 6 |

- **Acts:** rule and agent. A read that fails asks retry or exclude (`dec:discover:*`). A
  permission the token lacks becomes a **checklist item** for the operator.
- **Stores:** `control.entities` and `control.entity_sets`.

### Step 8: unknowns
- **Does:** anything a skill flags as unknown (an outside status check, an extension) goes to the
  unknown investigator agent, which may only use the read tools its skill grants.
- **Acts:** agent finds, a person confirms or rejects (`dec:unknown:*`).

### Step 9: mappings
- **Does:** rules map most items from source to canonical to target. An item no rule maps goes
  to the mapping agent, which proposes a mapping checked against the canonical model.
- **Acts:** agent proposes, a person approves (`dec:mapping:*`). A mapping that only imitates the
  source becomes a **pending rule**: tested in the sandbox org, then approved by a rule approver.
- **Stores:** `control.mapping_queue`, `control.rules`.

### Step 10: identities
- **Does:** each person gets a fate on GitHub: linked to an existing account, invited, kept as a
  name in history (a mannequin), or left out. A ladder of rules decides most; the identity agent
  looks at unclear ones.
- **Acts:** rule, agent, then a person for each one still unclear (`dec:identity:*`). Odyssey
  never links someone by guessing.
- **Stores:** `control.identity_map`.

### Step 11: effective access
- **Does:** compiles Azure DevOps permissions (org, project, repository, branch; deny wins;
  nested groups) into GitHub roles.
- **Acts:** rule. Anything that would give **more** access on GitHub than in Azure DevOps is a
  decision (`dec:access:*`).

### Step 12: target snapshot
- **Does:** reads what GitHub already has, so nothing is written blind.
- **Stores:** `control.target_fingerprints`.

### Step 13: reconcile
- **Does:** compares each planned object with GitHub and classes it:

  | Class | Meaning | Plan does |
  |---|---|---|
  | `absent` | nothing with that name | create it |
  | `identical` | already exactly so | nothing |
  | `equivalent` | same thing, written another way | nothing |
  | `drift` | Odyssey made it; someone changed it | a person chooses |
  | `conflict` | something else has that name | a person chooses |

- **Acts:** rule; `drift` and `conflict` are decisions (`dec:reconcile:*`).
- **Stores:** `control.reconcile_items`.

### Step 14: scope (optional)
- **Does:** when the profile sets `plan.scope_selection: true`, the run stops and lists every
  object. An operator leaves some out, with a reason. Whatever needs a left-out object is dropped
  with it (ADR-079).
- **Acts:** a person (`dec:scope`).
- **Stores:** `control.scope_exclusions`.

### Step 15: org DAG
- **Does:** turns the plan into operations and orders them by what each needs: teams before team
  access, repositories before branch rules. Each operation gets a **level** (0 to 11, see
  [05-execution-and-rollback.md](05-execution-and-rollback.md)).
- **Stores:** `control.plan_operations`.

### Step 16: waves
- **Does:** groups operations into batches by lane rules (`skills/plan/lanes.yaml`).

### Step 17: dry run
- **Does:** sends every write to the gateway in dry-run mode. The gateway returns the exact
  request it would send. Nothing reaches GitHub.

### Step 18: review
- **Does:** the plan reviewer agent writes the risks for the approver to read.

### Step 19: gate
- **Does:** rules still waiting for sandbox validation either hold the plan or are deferred
  (`dec:defer:*`).

### Step 20: seal and approve
- **Does:** writes the plan as a **manifest**: the sorted list of operations with their
  arguments, and a sha256 hash of it. The run waits for approval.
- **Acts:** a person with the approver role, who **did not start the run** (four eyes, ADR-060).
  They may send it back with a reason.
- **Stores:** `control.manifests` and `control.manifest_approvals`.

WF1 ends here with status `completed`. The approved hash is the only key that opens writes.

---

## 3. Executing: WF2

An operator starts `WF2_ExecuteLevels` with the run id (`POST /api/runs/{id}/execute`). It:

1. loads the approved manifest and checks its hash,
2. runs level 0, then 1, up to 11; within a level, the operations that are ready run in `ApplyEntityBatch` children,
3. sends each write through the gateway with the manifest hash and the operation id,
4. reads each write back and records the result in `control.execution_operations`,
5. on a failure, stops that path and asks a person: retry, skip, or hand over (`dec:exec:*`).

Details, and rollback, are in [05-execution-and-rollback.md](05-execution-and-rollback.md).

---

## 4. What must not happen

| Never | Because |
|---|---|
| A write without an approved manifest with the same arguments | the gateway refuses it |
| A write to the source org | the source is read-only; only plan-listed cutover steps may write |
| An agent holding a write tool | agents get read tools only |
| A decision answered by default | every open decision waits for a person |
| Bulk data passed through a model | agents see references and short summaries only |
| A second run started by a restart | the run id is the workflow id; Temporal replays it |
