# ADR-070: Repositories via GitHub Enterprise Importer

## Status
Accepted

## Context
Doc 10, 12.3 (L3) imports each repository with GitHub Enterprise Importer (GEI), then pushes
its LFS objects, sets the default branch, sets the property values, and archives a repository
whose source is disabled. What existed:
- `github.repos.import_from_ado` with GEI's preflight as its dry run (ADR-059); its write
  refused until this section;
- bulk jobs for snapshots in the gateway's job runner (ADR-044);
- the `github.gei` credential, handed only to `bulk.gei.*` tools (doc 10, 2.4);
- `Repository.uses_lfs` in the canonical model, never filled.

What GEI needs and does, from GitHub's documentation and its open-source CLI (`gh-gei`):
- a classic personal access token (fine-grained ones are refused; GitHub App tokens are not
  documented), of an owner or a user with the migrator role;
- `createMigrationSource(type: AZURE_DEVOPS, url: https://dev.azure.com)`, then
  `startRepositoryMigration` with the source URL `https://dev.azure.com/{org}/{project}/_git/{repo}`,
  the ADO PAT (`accessToken`) and the GitHub PAT (`githubPat`);
- the migration's `state`: `QUEUED`, `IN_PROGRESS` and `PENDING_VALIDATION` are pending,
  `SUCCEEDED` is done, anything else (`FAILED`, `FAILED_VALIDATION`, `NOT_STARTED`) failed;
- a log URL that expires one day after the migration ends;
- GEI brings the Git history, pull requests and the repository's branch policies, but not LFS
  objects.

The team chose (12.3 L3 questions):
- **Scope:** all of L3 (import, LFS, settings, properties, archive); the submodule pull request
  is L4, later.
- **Token:** an owner's classic PAT, named by the profile as a `secret://` reference.
- **Disabled sources:** both paths as a per-repository decision. Metadata-only is the default; the
  path that enables the source, imports and disables it again is built and tested, not run live.
- **Live:** payments-api first, then the other readable repositories.

## Decision
- **Action jobs.** The job runner runs two kinds of job: snapshots (ADR-044) and action jobs.
  - An action tool declares its job function; the runner calls it with the tool's context and a
    progress handle, and writes the rows it returns to the artifact store.
  - The progress handle saves a small checkpoint on the job (gateway migration 0004,
    `bulk_jobs.progress`), so a later attempt resumes rather than starting the work again. It
    also gives the time the job was queued.
  - Each action has a start tool (role `bulk`, the job) and a status tool (read) with the same
    arguments: `<start>_status`. The status tool is the start tool's read-back.
- **`bulk.gei.migrate_repo`** replaces `github.repos.import_from_ado` (which never wrote). Its dry
  run is the same preflight. The job:
  1. resumes a checkpointed migration id;
  2. else adopts a migration of that repository name created since the job was queued (an
     earlier attempt that stopped before its checkpoint);
  3. else checks the target name is free, starts the migration and checkpoints its id at once;
  4. polls the state, keeping the lease;
  5. copies the log to the artifact store before it expires. The log URL must be https on a
     GitHub host and is fetched without credentials.
  A failed migration fails the job for good, with its state and id; GitHub's reason goes to the
  log copy, not into the error.
  The ADO PAT reaches GEI as a mutation variable: the tool context hands a credential's secret
  only to a tool its purpose allows (`bulk.` for the ADO PAT, `bulk.gei.` for the GEI PAT).
- **`bulk.lfs.push`:** a mirror clone of the ADO repository into a scratch directory, a fetch of
  every LFS object, a push of all of them to the GitHub repository. Then a second, empty mirror
  of the GitHub repository fetches them back, and the object ids and sizes must be the same
  set. This downloads the objects twice, but checks with git alone what GitHub serves. A fetch
  that stops on a missing object still counts what came, so the missing ones are named (an
  attached `missing` part) and the job fails retryably.
  - Git runs with argument lists, under its own empty configuration. Each credential is an
    `http.extraHeader` for its own host only, in the child's environment, never in argv or a
    URL. The scratch directory is removed whatever happens. A step past two hours is stopped.
  - The GitHub side uses the App's installation token, the ADO side the ADO PAT; the GEI PAT
    stays with `bulk.gei.*`.
- **LFS in discovery:** `ado.git.list_lfs_usage` reads each readable repository's root
  `.gitattributes` on its default branch and returns only whether a line has `filter=lfs`; the
  file's text stays in the tool. A disabled repository is `null` (unknown), and the repo map
  makes unknown "may use LFS", since a push that finds nothing costs a clone and changes nothing.
  Limits: patterns in nested `.gitattributes` files are not read, and the read is one GET per
  repository inline even when the repository list goes bulk.
- **`github.repos.update`:** sets the default branch and `archived`, with a dry run that shows the
  difference and a read-back.
- **`github.repos.update`** (read-back `github.repos.get_settings`) runs three kinds: `update`
  (drift of a repository the platform made), `set_default_branch` and `archive`. Archive sets
  `archived` alone.
- **Order in a repository's operations:** at L3 the import (or the placeholder), the LFS push
  when the source uses LFS, the default branch and the property values, each after the import;
  archive at L6, after the L5 rulesets, because GitHub refuses changes to an archived
  repository.
- **Execution of a bulk operation:** the executor starts the job under the operation (role
  `bulk`) and reads its status as `service:execute` until it ends, heartbeating between reads.
  - Each bulk operation is a batch of its own, so imports run side by side up to
    `max_batches`; its activity has `execution.bulk_total_seconds` (6 h), a heartbeat timeout
    (`bulk_heartbeat_seconds`, 120 s) and reads every `bulk_poll_seconds` (15 s). Settings
    6.10.0. An execution started before these settings batches as it did.
  - The plan's dry run calls a bulk tool with role `bulk`, in dry run; it sends nothing.
- **A human's retry runs again:** `CallerContext.rerun_failed` (1.1.0) says a human chose to
  run a failed operation again; the executor sets it when the operation's stored status was
  `failed`.
  - A bulk start is idempotent by its job (ADR-044), so it skips the write replay; with
    `rerun_failed` a failed job is queued again as new: no attempts, no checkpoint, queued now.
    A retried GEI import starts a new migration and never adopts the failed one.
  - The write path had a gap since 12.2: a rejected write was stored as failed and replayed, so
    "retry" never sent it again. With `rerun_failed` the writer sends it again.
- **Disabled sources, as skill data:** a target skill's `source_options` names when to ask
  (`when: archived`, the source is disabled) and what each answer sets on the desired object.
  Reconcile reports an ask per such object the target does not hold yet; WF1's patched
  `source-options` step asks `dec:source:<hash>` before the DAG; an object not answered takes
  the default. `TargetOperations.variants` change the create's kind, and follow-ups gain
  `unless`, `before` and `after`.
  - `metadata_only` (default, sets `placeholder`): `github.repos.create_placeholder` creates the
    repository and a README naming the ADO repository (its dry run reads the README, so a retry
    after a crash completes it or finds nothing to do), then the property values, then archive.
    No import, LFS or default branch.
  - `enable_import` (needs a reason, sets `enable_source`): `ado.git.set_disabled` enables the
    source before the import, the import, LFS, default branch and property values run, then
    `ado.git.set_disabled` disables it again after the LFS push, then archive. It is the only
    ADO write tool; it reads the repository from the project's list, since ADO answers 404 for a
    disabled repository's own URL, and patches it by id.

## Consequences
- Bulk work stays in the gateway's job runner, a process that can run in the data plane. This
  extends ADR-044's departure from doc 10 to GEI and LFS: `urmp-worker` would need its own copy
  of the credentials broker, and credential handling has one home.
- GEI also creates GitHub branch protections from the ADO branch policies; the plan's rulesets
  are applied as well. Whether to remove the copies is decided after the first live import.

## Amendment, 2026-12-13: the first live import

The first live import (one repository) succeeded on GitHub, and the job still failed. Two
changes follow.

- **The log link redirects.** `migrationLogUrl` answers 307 to a signed URL on GitHub's
  importer storage (`octoshiftstorageprod.blob.core.windows.net`). A download now follows at
  most 3 redirects. It checks each hop against the allowed hosts and fetches it without a
  token. The provider client itself still never follows redirects, so an API call cannot be
  sent somewhere else. That one storage host is added to the log hosts, not all of Azure blob
  storage. The test fakes answer as GitHub does.
- **A human's rerun keeps the checkpoint.** This replaces "no checkpoint" above. A failed job
  is queued again with no attempts and queued now, and its checkpoint is kept. The job decides
  what in the checkpoint still holds:
  - A saved GEI migration that succeeded or is still running is read again, so a step after
    the import (here the log) can fail without the repository being imported twice. Before,
    the rerun started a new migration, and the target repository already existed.
  - A saved migration that ended in failure is replaced by a new start, as before.
  - The mannequin job keeps its `invited` mark, so a rerun does not send a second invitation.
