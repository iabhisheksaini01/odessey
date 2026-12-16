# ADR-058: Lanes, waves and quiet windows

## Status
Accepted

## Context
Doc 10, 10.2 (`classify_lane`, `plan_waves`, `find_quiet_windows`):
- each repository gets a lane (Express, Assisted, Expert) from its counts: native and emulated
  rules, pending rules, and conflicts or decisions;
- repositories run in waves, a dependent after what it depends on (doc 10's example puts
  `checkout-web` after `common-lib`);
- each wave runs in a quiet window found from Analytics `PipelineRuns`. With no runs, a default
  window (Saturday 02:00 to 05:00 IST) applies, and the Plan Reviewer records it.

The doc's counts are illustrative; the real ones come from the first run.

What existed:
- the org DAG (ADR-057);
- submodules read during topology (`ado.git.list_submodules`, kept in the topology reads);
- no pipeline-run read and no lane or wave settings.

The team chose (10.2 questions):
- lane rules as pack data;
- waves by dependency, capped in size;
- an Analytics read tool plus the profile's default window.

## Decision
- **`ado.analytics.pipeline_runs`** (read, `ado.analytics` budget):
  - it reads a project's runs completed since a date, with `$select` of id, start and
    completion only;
  - it returns the run count and runs per weekday and hour in UTC, never the runs. A run counts
    at its start, or at its completion when it has no start.
  - Analytics cannot group by hour of day, so the tool counts.
- **OData paging:**
  - the ADO dialect follows `@odata.nextLink`, but only to the same Analytics host and
    organization over https. Any other link is UNREADABLE, so a response cannot send the PAT
    elsewhere;
  - this sits in the gateway's one pagination home.
- **Settings** `plan` (profile schema 6.6.0):
  - `max_repos_per_wave` (20), `window_hours` (3), `analytics_days` (30), `min_runs` (20);
  - `default_window`: weekday, start, hours and an IANA timezone (Saturday 02:00, 3 hours,
    Asia/Kolkata).
- **Lane rules are pack data** (`skills/plan/lanes.yaml`):
  - the first rule whose conditions all match a repository's facts decides, and the last rule
    has no conditions;
  - conditions use the maps' predicates (a value, or `{gt: 0}`), over these facts:
    `disabled_source`, `gap`, `emulated`, `pending`, `decisions`, `native`;
  - the pack's rules:
    1. Expert when the source is disabled or a rule is a gap;
    2. Assisted when a human decided, a rule is pending, or a rule is emulated;
    3. otherwise Express.
- **A repository's facts** (activity `plan_waves`; per repository the DAG creates or updates):
  - **native, emulated, gap:** each policy's lowering through `policy.map.yaml` with the same
    tables as the desired state (`policy_lowerings`). A project policy reaches each repository
    of its project;
  - **pending:** an 8.2 proposal waiting for the sandbox, and a policy that cannot map yet (a
    GitHub handle or a profile setting it needs, or no rule). These need a human to supply
    something, not a GitHub capability, so they never make a repository Expert;
  - **decisions:** distinct decisions on its operations (9.2 conflicts and drifts on the
    repository or its rulesets), 8.4 widenings on it, and 8.3 guests made outside
    collaborators on it;
  - **depends_on:** the ADO repositories its submodules embed, from the topology reads.
- **Waves** (`engines/waves.py`, pure):
  - a repository is one wave after the latest of those it depends on, within the cap; a full
    wave spills forward;
  - a dependency outside the plan is a finding, not a wait. A dependency cycle fails the plan;
  - an operation's wave is its repository's (for a repository or a ruleset on one), or 0 for
    org-level work, raised to the latest wave of any operation it waits for. A team's grants
    run in the wave of its last repository;
  - each planned operation stores its wave.
- **Quiet windows:**
  - per wave, the projects' run histograms are added up and the span of `window_hours` with
    the fewest runs is chosen (UTC, ties to the earliest in the week). Wave 0 uses every
    project;
  - fewer runs than `min_runs` show no reliable quiet time, so the default window applies and
    a `quiet_window_unknown` finding names the count, the projects and the window.
- **Output:**
  - the lanes go to `{tenant}/{run_id}/plan/waves.jsonl.gz`;
  - `DiscoveryResult.waves` holds lanes, waves and findings;
  - the patched WF1 step `waves` runs after the org DAG;
  - the reads are made by `service:plan-windows`.
- **Recorder:** `--plan-runs` records each project's pipeline-run read. The rig serves those
  recordings by path, since the date in the query moves with each run.

## Consequences
- **Verified on the planted recordings** (full pack):

  | Repository | Lane | Why | Wave |
  |---|---|---|---|
  | `pipeline-templates`, `infra-terraform` | assisted | a rule waits | 1 |
  | `common-lib` (created as `common-lib-ado`) | assisted | a human decided (its conflict) | 1 |
  | `payments-api` | expert | one rule is a gap | 1 |
  | `payments-worker` | express | | 1 |
  | `cart-service` | assisted | 2 decisions (the contractor's widening, the guest) | 1 |
  | `legacy-billing` | expert | disabled source | 1 |
  | `checkout-web` | assisted | a rule waits | 2, after `common-lib` |

  - **Windows:** the seeded org has 2 pipeline runs in 30 days (runs with no agent), under
    `min_runs`, so every wave uses the default window, with a finding each.
  - **Where we differ from the doc's table:** it shows `payments-api` as Assisted; one of its
    policies maps to a gap, so here it is Expert.
- **Not built yet:**
  - **Template and package dependencies:** come with the CI/CD and packages domains.
  - **The Plan Reviewer** (10.3) reads the findings.
  - **Windows shown in the default timezone:** computed windows are in UTC.
- **Replay:** history set `2026-12-09-waves`.
