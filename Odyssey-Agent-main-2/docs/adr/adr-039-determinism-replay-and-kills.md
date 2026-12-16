# ADR-039: Determinism, recorded histories and killed workers

## Status
Accepted

## Context
Doc 10, 5.5:

- Workflow code uses only Temporal APIs for time, randomness and I/O. Engines and agents run in
  activities.
- Code changes during long runs are gated with `workflow.patched("…")`.
- CI replays recorded histories from earlier POC runs (`Replayer`), so a refactor cannot break a
  migration that is in flight.
- **Phase 5 exit:**
  - killing any worker at any point of WF1 resumes it without duplicate LLM calls or duplicate
    tool calls, checked through the ledger;
  - a plan approval sent while workers are down is applied when they return.

Most of the determinism rule was already in place. Workflow code only orders activities,
children and timers (ADR-035), and the Temporal sandbox refuses I/O inside it. Each agent node
saves its checkpoint before the next one runs (ADR-030, ADR-035).

What was missing:

- **Replay:** one test replayed a history that it had just recorded on the same code, so it
  could not catch a change.
- **Kills:** nothing sent SIGKILL. ADR-035 tested a retryable error and left the killed process
  untested.

The 5.5 code sample shows WF1 as it will end, with the topology decision, mapping, the target
snapshot, the org plan and its approval. Those steps come with Phases 6 to 10. WF1 returns
`DiscoveryResult` until the plan exists.

## Decision
- **Recorded histories:** `tests/replay/histories/{set}/{scenario}/{workflow id}.json`, one file
  per workflow, children included.
  - **Source:** runs on the integration rig with the contoso data. This was the user's choice.
    Histories from live POC runs carry the seeded org's real name, which this repo must not
    contain.
  - **Recording:** `URMP_RECORD_HISTORIES=<set>` runs `tests/integration/test_record_histories.py`.
    It records seven scenarios:
    - a deterministic run;
    - an agentic run;
    - a decision answered `exclude`;
    - `retry`, then `exclude`;
    - a run reminded by its durable timer;
    - an abort during the wait;
    - a run started paused, then resumed.
  - **No overwriting:** a scenario folder that exists is never recorded over. Histories exist to
    hold the old code's commands, so rewriting them would hide what they are there to catch.
    New coverage is a new set.
  - **Scrubbing:** Temporal stores each worker's `pid@host`, in `identity` and in sticky queue
    names, and each failure's stack trace with local paths. Replay reads none of them, so the
    recorder blanks them. A unit test decodes every payload of every committed history and fails
    on a local path, an email address or a `pid@host`.
  - **First set:** `2026-12-06-discovery`, 18 histories.
- **Replay test** (`tests/unit/control/test_replay_histories.py`):
  - It is a unit test because the replayer needs no server. It runs with every unit run, and CI
    will run it when CI exists (CI is outside the POC).
  - Every history must replay on the current workflows with the current data converter.
  - Every registered workflow type must have at least one history.
  - Payloads are decoded with the current contracts, so a contract change that old inputs cannot
    meet fails replay too. A new field on a workflow input needs a default.
- **The `workflow.patched` rule** (stated in `workflows.py`):
  - A change that a running workflow would see goes behind `if workflow.patched("<id>"):`. That
    covers adding, removing or reordering activities, children or timers, or changing their
    types or ids. The id is short kebab-case naming the change.
  - When no run on the old code remains, the patch becomes `workflow.deprecate_patch("<id>")`.
    It is removed in a later change, together with the history sets recorded before it.
  - The replay test is what enforces the rule.
- **Kill test** (`tests/integration/test_worker_kill.py`):
  - **Setup:**
    - The control worker runs in its own process (`tests/worker_process.py`). It runs the real
      workflows, activities, stores and agent checkpoints, and reaches the gateway over HTTP.
    - The gateway runs in the test process under uvicorn, so its ledger outlives every worker.
    - Only the model is scripted, with a short delay so that kills land while it answers.
  - **Kills:** WF1 is killed with SIGKILL four times:
    1. once the run is recorded;
    2. after the first tool call;
    3. once an invocation has made both its reads since the last kill, so that a worker that
       lost its progress would repeat a read whose successor had returned;
    4. after the next model call.

    A new process takes over after each kill. Each kill must find the run still running.
  - **The duplicate rule, as the user chose it:** no call whose reply was saved runs again. A call
    cut off by a kill, whose reply arrived but was not yet in the agent's checkpoint, may run
    once more. The test checks the gateway ledger by tool and arguments, and `llm_calls` by
    invocation and output digest. A call may appear twice only with a kill between the two, and
    only if it was its invocation's last call before that kill. The checked run must end with
    the same records as a run with no kills.
  - **Approval while down:** a second test kills the worker while a decision waits, sends the
    answer with no worker running, and starts a new process. The answer is applied, and no read
    runs twice.
- **Bug found by the kill test, fixed in the agent template** (amends ADR-030). LangGraph saves a
  node's writes when the node finishes, then saves the step's checkpoint. A kill between the two
  leaves a snapshot that already holds the node's writes but names no next node, because the
  successors are planned with the checkpoint. The template read "no next node" as "finished",
  found no result, and failed the invocation with `CONFIG_INVALID`.
  - Now a run is finished only when it holds a result. Otherwise it resumes, and LangGraph plans
    the successors from the saved writes without running the node again.
  - Two unit tests stop the checkpointer in that gap: after the start, and after `act`.

## Consequences
- **Verified:**
  - All 18 histories replay.
  - Adding one activity to WF1 without a gate fails all seven WF1 histories with Temporal's
    nondeterminism error (TMPRL1100). The same change behind `workflow.patched` replays them all.
  - The kill test passes. With per-step checkpoints turned off (`durability="exit"`), it fails:
    a read runs again after a later read of its invocation had returned.
  - The template tests fail on the old finished check.
- **What "no duplicates" costs:**
  - A model call cut off by a kill can run, and be billed, twice.
  - A read cut off by a kill reaches the provider twice and has two ledger rows.

  The stricter choice was a reply store that returns a stored reply for a repeated call. It was
  not built: it stores provider data and model output, and adds a migration and gateway changes.
- **Not covered:**
  - killing the gateway or the Temporal server;
  - histories of WF0, WF2 and WF3, which come with those workflows;
  - the plan approval itself (Phase 10). The decision answer stands in for it, as in ADR-037.
- **The kill test takes about a minute.** Each kill waits for the dead worker's activity attempt
  to time out (5 seconds) and its workflow task to move off the dead sticky queue.
- Amends [ADR-030](adr-030-agent-template.md) (when a run counts as finished) and
  [ADR-035](adr-035-discovery-workflows.md) (its untested kill and missing replay are now built).
