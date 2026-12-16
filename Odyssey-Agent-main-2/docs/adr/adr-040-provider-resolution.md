# ADR-040: Provider resolution and hard-stop constraints

## Status
Accepted

## Context
Doc 10, 6.1: before any agent runs, a run must know exactly what it talks to. The plan lists
these probe tools:

- `ado.core.get_connection_data`;
- `ado.core.get_org_region`;
- `github.meta.get`;
- `github.orgs.get`;
- `github.orgs.get_plan`.

The resolution names the source (flavor, scale unit, region, tenant) and the target (flavor,
plan, EMU, data residency), and lists constraints. Two of them would stop a real client:

- ADO Server as the source, because GEI migrates only from ADO Services;
- a residency mismatch.

For the POC, the residency mismatch is recorded as an accepted constraint, so the mechanism is
exercised.

What the providers' APIs show, checked on the seeded org and the POC target org (GET only):

- **ADO region:** ADO has no region field. The org's scale unit appears only in `connectionData`
  with `connectOptions=IncludeServices`, as the host of the `HostGuidAccessMapping` access point
  (`tfsprodcin2.visualstudio.com`). That call returns about 380 KB, almost all of it service
  definitions. Without the option, the access mappings are missing. No response header names
  the scale unit.
- **ADO tenant:** the connecting identity's descriptor is `<type>;<tenant id>\<account>`. On the
  seeded org it matched the resource tenant.
- **GitHub plan:** an App installation token can read the org's plan (`plan.name`). `GET /meta`
  carries `installed_version` only on GitHub Enterprise Server.
- **GitHub EMU:** no org or meta field says whether an org is in an Enterprise Managed Users
  enterprise.

## Decision
- **Probe tools:**
  - `ado.core.get_org_region` makes one `connectionData` call with `IncludeServices` and returns:
    - the deployment type;
    - the scale unit, the first DNS label of the host-GUID access point;
    - the Entra tenant from the descriptor, or none for an identity without one.

    That one call carries everything 6.1 needs, so resolution does not also call
    `get_connection_data`.
  - `github.meta.get` returns `installed_version`.
  - `github.orgs.get` returns the id, the login and the plan name. The plan comes with the org,
    so there is no `get_plan` tool.

  All are read tools on the existing read budgets. The gateway registers
  `GATEWAY_TOOLS = ADO_TOOLS + GITHUB_TOOLS`.
- **Caller:** resolution calls the gateway as `service:resolver`, with the read role and no
  skill. Every probe goes through the scope allow-list and is in the ledger.
- **Region table:** the table lives in the skill pack, at
  `skills/providers/azure-devops/regions.yaml`, so a run pins the table it resolved with. It
  maps the code in `<service>prod<code><n>` to a region and a geography.
  - ADO publishes neither the codes nor their regions, so a code is added only once it is
    observed on a live org. Today the table holds one code: `cin`, Central India, India.
  - An unknown code, a scale unit of another shape, or no scale unit leaves the region unknown.
    That is a hard stop: data residency cannot be checked.
  - The pack goes to 0.4.1.
- **EMU:** the profile states it as `target.emu`, default false. Settings schema 6.2.0.
- **Engine:** `urmp_control.engines.providers.resolve_providers` is pure. These product facts
  live there as constants:
  - `hosted` is ADO Services;
  - GEI needs the `enterprise` plan, that is GHEC;
  - github.com keeps data in the United States.

  It returns `ProviderResolution`, with source, target and constraints, in a fixed order:

| Constraint | Hard stop | When |
|---|---|---|
| `source-not-cloud` | yes | the deployment type is not `hosted` |
| `target-not-ghec` | yes | GHES (`installed_version` set), or a plan other than `enterprise`, or no plan visible |
| `region-unknown` | yes | the scale-unit code is not in the table |
| `residency-mismatch` | yes | the source geography differs from the target's |
| `identity-strategy` | no | `invite_and_link` for non-EMU, `scim` for EMU |

- **Departures from the plan's example output:**
  - `static_fields` is left out. The tenant is already the run's. `network_zone` and
    `data_plane` come with the data plane in Phase 12.
  - `api_version` and `auth` are left out. They are facts of the code and the profile, not of
    the org.
  - `gei` is left out. There is no GEI PAT yet, and granting the migrator role is 6.3.
  - The target states a `geography` in place of `data_residency`. The gateway's GitHub dialect
    reaches `api.github.com` only, so a GHE.com target with residency cannot be resolved yet.
  - The tenant is `tenant_id` (null or a GUID), not a `tenant_kind` label.
- **Storage:** migration 0005 adds `providers` (jsonb) to `control.runs`.
  - The resolution is saved once.
  - A retry, or a restart of the run, gets the stored resolution back and probes nothing again.
  - Another resolution for the same run is a conflict.
- **WF1:** a new `resolve_providers` activity runs after `record_run`, behind
  `workflow.patched("resolve-providers")` (ADR-039).
  - A run started paused waits before it probes.
  - Each hard stop not in `RunInput.accepted_constraints` becomes a decision:
    - id `dec:constraint:<id>`;
    - options `accept` and `stop`, default `stop`;
    - answered by an approver, through the same gate and reminders as discovery decisions
      (ADR-037).
  - A `stop`, or an abort while a hard stop waits, ends the run as aborted before any plan. The
    result has no pack, no plan source and no domains. This is why `DiscoveryResult.pack` and
    `plan_source` became optional.
  - `DiscoveryResult.providers` carries the resolution.
- **Accepted up front:** `control.accepted_constraints` in the profile is copied into
  `RunInput.accepted_constraints` when the run starts. This is how a POC accepts
  `residency-mismatch` for every run. Until the control surface exists, the profile holds this,
  as it holds roles (ADR-037). The example profile accepts nothing.
- **Recordings:** these are recorded from the live orgs, GET only, and scrubbed:
  - `connection_data.services` comes from `scripts/record_ado_fixtures.py`. The service
    definitions are trimmed.
  - `tests/fixtures/github/{meta,get_org}.json` come from a new
    `scripts/record_github_fixtures.py`.
    - It gets its token from the gateway's own App token source.
    - It replaces the org's login, id, node id, enterprise, emails and free text.
    - It samples `/meta`'s lists to two entries each.
- **Histories:** a new set, `2026-12-06-providers`, holds 21 histories. It adds two scenarios: a
  hard stop accepted, and a hard stop stopped. The first set, which has no patch marker, still
  replays.

## Consequences
- **Verified:**
  - Live, against the seeded org and the POC target org:
    - the three probes read a `hosted` org whose scale-unit code is in the table, with a tenant;
    - the target is github.com with plan `enterprise`.
  - Live WF1 resolved the providers. It answered its hard stop with `accept` as an approver, and
    went on to discover every seeded repository.
  - Integration tests cover:
    - the probes come first;
    - the decision, then accept and stop;
    - an abort while waiting;
    - an abort while started paused;
    - a restart that reads the stored resolution.
  - Every WF1 history of both sets replays.
  - Mutation checks, 13 of 13 killed:
    - removing the patch gate fails the old set;
    - skipping resolution fails the new set;
    - asking accepted constraints fails, and so do the engine, store, tool and recorder mutants.
- **Kills during resolution:** resolution saves nothing until it has its answer. A worker killed
  mid-resolution runs all its probes again, from the first. That is within ADR-039's rule, since
  none of those replies was saved.
  - The kill test now kills once during resolution and once after the first agent read.
  - It checks that probes repeat only from the start, and never after an agent has read.
- **Test rig:**
  - `Rig.discover` fails after 60 seconds. Before, a run left waiting for a decision hung the
    test.
  - `stop_runs` ignores runs that completed while visibility still listed them as running.
- **Not covered:**
  - GHE.com targets with residency;
  - GEI availability and the migrator role (6.3);
  - region codes beyond `cin`.

  ADO Server cannot be reached today either: the profile and the ADO dialect accept only
  dev.azure.com. Its rule exists for when they do.
- **What residency costs:** the check is only as good as the table and the github.com
  geography constant. A wrong row would hide a mismatch, which is why rows come only from
  observed orgs.
- Amends [ADR-020](adr-020-ado-read-toolbox.md) (a new ADO read tool),
  [ADR-035](adr-035-discovery-workflows.md) (WF1's first step) and
  [ADR-037](adr-037-human-in-the-loop.md) (a second kind of decision).
