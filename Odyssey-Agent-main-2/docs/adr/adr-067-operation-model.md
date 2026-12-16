# ADR-067: The operation model for execution

## Status
Accepted

## Context
Doc 10, 12.1 describes one operation of an approved plan as execution runs it:
- operation id, manifest hash, level, tool, arguments, `depends_on`, a compensation that undoes
  it before cutover, and a status;
- arguments as a template with `ref://op:<id>/outputs.<field>` placeholders, resolved at
  execution from the outputs of completed operations;
- the resolved body's hash must equal the manifest's compiled body hash, except for the declared
  `ref://` fields. Otherwise the result is `MANIFEST_MISMATCH`, which is critical.

What existed:
- **Write tools take names, not GitHub ids** (ADR-059). A team is named by slug, a repository by
  name, a ruleset's bypass teams by slug, a team's parent by slug. The gateway's toolbox looks
  up the id when it writes. So a plan operation's arguments are fully known when the plan is
  sealed, and the manifest's `args_sha256` matches exactly.
- **Bodies were not checked at execution.** The manifest records each operation's dry-run
  `body_sha256`, but the gateway compared only the arguments hash.
- **That hash also held looked-up ids.** A dry run hashed `None` for a team created earlier in
  the plan, or the team's real id when it already existed. The invite dry run hashed the login
  where GitHub is sent a numeric id, so its dry-run body never matched what it sent.
- **Arguments were not stored.** The manifest and the dry run keep only hashes.
- **The gateway keeps a record per write** (`gateway.operations`, ADR-016). The control plane
  had no run-level status per operation.

The team chose (12.1 questions):
- **References:** names, with ids looked up at call time.
- **Body check:** in the gateway.
- **Arguments:** stored at seal.
- **Scope:** the model and the checks. Nothing executes yet; 12.2 runs levels.

## Decision
- **Named references instead of operation outputs:**
  - A write tool declares `request_body`: the request it sends, built from its arguments alone.
    Each id it looks up is written `ref://<kind>/<name>` (`ref://team/payments-leads`,
    `ref://user/<login>`).
  - Three tools look ids up:
    - `github.teams.put`: `parent_team_id`;
    - `github.rulesets.put`: each `bypass_actors[].actor_id`;
    - `github.orgs.invite`: `invitee_id` for a login.
  - The dry run hashes `request_body(args)`.
  - The write resolves refs only at the fields it knows hold one, after the check. A value
    from the source, such as a status check name, that happens to start with `ref://` is never
    replaced.
  - This departs from doc 12.1's `ref://op:…/outputs.id`. An operation's arguments never
    depend on another's output. A future tool that can only take an id adds output references
    then, as its own extension point.
- **The body check** (`check_approved_body`, a gateway pipeline step after the arguments check):
  - An approved operation now carries both hashes (`ApprovedOperation`).
  - When the manifest records a body hash, the gateway hashes the tool's `request_body` for the
    validated arguments.
  - A different hash is refused with the new tool error `MANIFEST_MISMATCH`, before anything is
    sent. So is a tool that cannot show its body. The error is critical and never retried
    (doc 12.4: hold the level, no auto-fix).
  - Operations with no recorded body (deletes, foundation and sandbox manifests) are checked by
    arguments alone, as before.
  - The seven tools a target skill runs to create or change something all declare
    `request_body`, and a test keeps it so.
- **The operation contract** `ExecOperation` (schema `execution.operation` 1.0.0):
  - Fields: tenant, run, operation id, manifest hash, level, tool, arguments, arguments hash,
    body hash, `depends_on`, compensation, status, output, ledger id, error.
  - The model refuses arguments that do not hash to `args_sha256` (`arguments_digest`, the same
    hash the gateway takes of a validated call). It also refuses an operation of another run, one
    that waits for itself, a success without output and a failure without an error.
  - Status: `pending → running | skipped | escalated`, `running → succeeded | failed |
    ambiguous`, `ambiguous → succeeded | failed`, `failed → running | escalated`.
- **Compensation is skill data:**
  - A target skill's `operations.compensation` names the operation kind whose tool undoes a
    create. `code.repo` and `code.ruleset` name `delete`.
  - The compensation's arguments come from that tool's builder and are allowed only before
    cutover.
  - Teams, properties and invitations have no delete tool, so their creates have none. Rollback
    itself is 12.4.
- **Stored at seal** (`control.execution_operations`, migration 0026):
  - After the manifest is saved, seal builds each operation's arguments again from the run's
    records, with the same builders and facts as the dry run, plus its compensation. It checks
    them against the approved hashes (`ManifestMismatchError` otherwise) and stores them
    `pending`. Saving again adds nothing; other content is a conflict.
  - The database refuses a change to anything approved, a delete, and a status that does not
    move forward. Reading back a row whose arguments no longer give its hash is a
    `MANIFEST_MISMATCH`, so it never runs.
  - The workflow is unchanged: seal is the same activity with the same result.
- **A bug found on the way:** the argument builder for `github.rulesets.delete` named the ruleset
  by the DAG's target (`<repository>/<name>`) instead of its name. A planned delete (a "replace"
  conflict choice) found nothing and did nothing. It now uses the item's name.

## Consequences
- **Verified:**
  - every tool a target skill runs shows its request, and its dry run hashes exactly that;
  - a team, a ruleset and an invite by login send the shown body with only the looked-up ids
    filled in;
  - a write whose body differs from the approved one is refused before it is sent, and the
    ledger records `error:MANIFEST_MISMATCH`;
  - a full run's sealed plan stores every operation pending with its approved arguments; a
    created repository or ruleset carries its delete, a team carries none;
  - the database refuses changed arguments, deletes and backward status; a tampered row is a
    mismatch.
- **Changed hashes:** dry-run body hashes of teams with a parent, rulesets with bypass teams and
  invites by login now hold refs. A plan sealed before this change keeps its manifest. A re-plan
  shows those operations as changed, and a new plan needs approval anyway.
- **Not built yet:** running the operations (12.2), per-level executors (12.3), failure handling
  and rollback (12.4).
