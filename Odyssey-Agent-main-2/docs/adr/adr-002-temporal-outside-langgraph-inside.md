# ADR-002: Temporal outside, LangGraph inside agent nodes

## Status
Accepted

## Context
An org migration runs for hours or days. It waits on human approvals and quiet windows, survives
process restarts, retries failed provider calls and has to be replayed when something goes wrong.
Agents need a reasoning loop (call tools, read results, decide again) that is short-lived and
bounded.

## Decision
- Temporal owns durable orchestration: workflows, levels L0 to L11, retries by error class,
  timers, approval signals and compensation.
- LangGraph runs only inside a Temporal activity, for the reasoning loop of one agent call. The
  graph takes typed state in and returns typed state out.
- Workflow code stays deterministic: no I/O, no wall clock, no random values. All I/O happens in
  activities.
- Durability comes from Temporal history, not from LangGraph checkpoints.

## Consequences
- A crash resumes from the last completed activity. An agent call that was in flight runs again,
  so agent nodes must be safe to repeat.
- Agent state must be serializable and small; large data goes by reference (ADR-004).
- The team has to learn two frameworks, each used for one job.
- Workflow changes need replay tests against recorded histories.
