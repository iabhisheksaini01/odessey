# ADR-044: Extraction modes, volume probes and bulk snapshots

## Status
Accepted

## Context
Doc 10, 7.1 gives each entity one of three extraction modes: `agentic`, `deterministic` and
`bulk` (a `bulk.*.snapshot` job that writes S3 JSONL plus counts). A domain supervisor on the fast
model reads the skills index and probe counts and outputs an `EntityExtractionPlan`. A
deterministic rule overrides the supervisor when volume is over the skill's limit. Until now
`plan_domain` gave every skill its declared mode, without a count or a model.

Two limits shape the modes:

- The gateway keeps a tool result inline up to 200 items or 64 KiB (ADR-018). A larger result
  becomes an artifact handle, which the inline extractor cannot map. For `ado.git.list_repos`,
  at about 700 bytes per repository, that is roughly 90 repositories.
- The entity agent passes every item through the model, so its cost grows with the count.

Doc 10 runs bulk jobs in `urmp-worker`, the data-plane Temporal worker, "invoked as gateway
tools", with a `start`, `status` and `logs` tool per job. ADR-001 and ADR-002 keep deployables
from importing each other, so `urmp-worker` cannot use the gateway's toolboxes, credentials
broker or rate budget.

The team chose (7.1 questions): build one real bulk job, a snapshot of `code.repo`; keep the
volume rule's data structured in the skill; only `code.repo` for now; one approval per run for
the snapshot manifest.

## Decision
- **Volume in the skill:** `volume: {probe: {tool, args, count}, agentic_max, inline_max}` in
  `SKILL.md`. The probe is a read tool with arguments rendered from the scope; `count` is the path
  of a number or a list in its data. `volume_hint` stays as free text for the supervisor. The repo
  skill (0.3.0, pack 0.6.0) sets `agentic_max: 25` and `inline_max: 80`, under the inline cap
  with room to spare.
- **Supported modes:** `Skill.modes()` is derived from the skill, not only from the declared
  mode. `deterministic` needs an extractor, `bulk` needs an extractor call that names a bulk
  tool (`bulk:` on the call, with `rows: $.items`), and `agentic` needs evals. A declared mode the
  skill cannot run is not offered. A skill with no mode at all is skipped, with the reason.
- **Volume rule (`choose_mode`):** over `inline_max` only `bulk` is allowed; over `agentic_max`
  `agentic` is not. A pick inside the allowed set stands (`mode_source: agent`). Otherwise the
  rule picks the declared mode if it is allowed, else the heaviest allowed (`rule`, with the
  reason). An unknown count allows every supported mode. With no bulk mode past `inline_max`,
  the rule falls back to an inline mode and says so, so a human sees why it may fail.
- **Probes:** one read per candidate whose skill has a probe, as `service:mode-probe` (read
  role). A refused probe leaves the count unknown, and the extraction then reports the refusal
  itself. A retryable error is raised for the activity retry. A result moved to an artifact is
  counted from the handle's `count`, if its `item_schema` is the probe's list.
- **Domain supervisor:** asked only for candidates with more than one allowed mode. The input is
  `ModeEvidence` (each candidate's skill, declared and supported modes, count, limits and hint),
  quoted as `urmp:mode-evidence`. The output is `ModeProposal`, one pick with a reason per
  candidate (schema `discovery.mode_proposal`). It is sent back once for an unknown candidate,
  an unsupported mode or a missing pick. If the model cannot answer, the fallback is no picks,
  so every candidate gets its declared mode, judged by the rule. Prompt `domain_supervisor@1`
  on the `fast` alias. The plan is saved per domain, so a retry, a later round or a restarted
  worker does not probe or ask again.
- **Bulk tools:** a bulk family is two tools built from one source read tool:
  `bulk.<family>.snapshot` (role `bulk`) starts a job, and `bulk.<family>.find` (read) is both its
  read-back and its status. The source must be a read tool whose output is an item list; the
  snapshot takes the same arguments. A job's id is derived from tenant, run, tool and arguments
  hash, so starting it again returns the same job. The first family is `bulk.code.repos`, over
  `ado.git.list_repos`. There is no `logs` tool: each attempt is a row in the gateway ledger.
- **Job runner, not `urmp-worker`:** API snapshots run in `urmp-gateway jobs`, a process of the
  gateway package with the same registry, toolbox clients, credentials broker, rate limiter,
  ledger and scope policy as `serve`. This departs from doc 10. The gateway authorizes the start
  under the approved manifest; the runner checks the stored arguments hash and the scope again,
  runs the source tool, and writes every item to the artifact bucket through the shaper. Jobs live
  in `gateway.bulk_jobs` (gateway migration 0003). A claim takes a lease with
  `FOR UPDATE SKIP LOCKED`, and every later change names the attempt it claimed, so a runner
  that lost its lease changes nothing. A retryable error requeues the job, up to 3 attempts. A job
  whose last attempt's runner stopped fails with `UNREADABLE`. `urmp-worker` stays for the jobs
  that need the data next to them: GEI, git mirror, LFS.
- **Snapshot manifest and decision (WF1, patched `snapshot-decision`):** after `plan_domains`,
  the workflow plans every domain first. If any plan holds bulk invocations, `prepare_snapshots`
  turns each bulk call of each invocation into an operation: tool, the arguments the call
  renders from the scope, and an operation id from run, invocation and call. The operations form
  a `snapshot` manifest (control migration 0009), saved unapproved. The arguments must be the
  tool's full argument set, because the gateway compares their hash with the validated
  arguments. One decision follows, `dec:snapshot`, answered `approve` (the default, since a
  snapshot only reads the source) or `skip`, by an approver. Its question lists each job and its
  arguments. On approve, `approve_snapshots` records the approval, and each bulk invocation
  carries its grant (manifest hash and operation per call) into its child. On skip, or in a run
  started before this step, bulk invocations are reported as skipped. An abort while the
  decision waits ends the run with its plan and no domains.
- **Bulk extraction:** a bulk invocation starts each of its jobs as `worker:bulk-extract` under
  its grant. It then reads the job with the find tool as `service:bulk-extract` until the job
  ends, heartbeating between reads. It reads the rows back and runs the same extractor and
  mapping as `deterministic`, with those rows in place of that call's response. The other calls
  (for the repo skill, the wikis) are made as usual. The set's source is `bulk` (control
  migration 0010).
- **Reading artifacts in control:** `storage/artifacts.py` reads only from the profile's
  `storage.s3_bucket`. It checks media type, size and sha256 against the ref, and the line count
  against `records`, before a row reaches the mapping. A store failure is
  `ARTIFACT_UNAVAILABLE`, retryable. It is the second module in control that imports boto3, after
  the Bedrock adapter. The boundary test lists both.

## Consequences
- A project with more repositories than one inline response holds is now read in full, by
  snapshot, instead of failing on an artifact handle.
- Every run with a choice makes one extra fast-model call per domain, and one probe read per
  candidate. For the seeded org's three projects, that is one call and three reads.
- A run with bulk invocations needs `urmp-gateway jobs` running. Without it, the jobs stay
  queued; the extraction waits until its activity timeouts run out, then fails and becomes a
  decision (retry or exclude, ADR-037). A retry finds the same queued job.
- The control worker now needs object-store credentials (standard AWS chain) to read snapshots.
- Verified on the local stack (Temporal, Postgres, RustFS) with the recorded org and a scripted
  model: approved, skipped and aborted snapshot runs; the kill tests; and replay of every
  recorded history, plus the new set `2026-12-07-modes`. Not yet verified against the live org.
- Only `code.repo` has a probe and a bulk call. Other skills gain them as data: a `volume` block,
  a `bulk:` on a call, and a `snapshot_tools(...)` family in the gateway.
