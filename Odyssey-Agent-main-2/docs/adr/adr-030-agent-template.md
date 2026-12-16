# ADR-030: Agent template: LangGraph loop, limits, fallback and Postgres checkpoints

## Status
Accepted

Amended by [ADR-031](adr-031-agent-catalog-and-entity-agent.md),
[ADR-032](adr-032-prompt-registry.md), [ADR-035](adr-035-discovery-workflows.md) and
[ADR-039](adr-039-determinism-replay-and-kills.md).

## Context
Doc 10, 4.2 sketches `build_agent_graph`. It is a LangGraph `StateGraph` with these nodes:

- `reason` calls the model;
- `act` makes MCP tool calls through the gateway;
- `validate` checks the output with Pydantic and the agent's rules;
- `fallback` is deterministic and defined per agent.

The edges:

- `reason` goes to `tool`, `submit` or `limit`;
- `validate` goes to `ok`, `retry` or `fail`, with exactly one retry carrying the validation
  error;
- `act` goes back to `reason`;
- `fallback` ends the run.

The rest of the sketch:

- a `PostgresSaver` checkpointer with `thread_id = run:agent:invocation`;
- limits of 12 steps, 20 tool calls, 180 seconds and 60,000 tokens per call;
- each agent runs inside one Temporal activity, and a retried activity resumes from the last
  completed node;
- the pipeline never depends on the agent being right.

The sketch puts `ctx: AgentContext` in the graph state. That context holds a Python class (the
output model), a caller context and, through the gateway client, a bearer token.

These facts were checked against the installed packages (langgraph 1.2.25,
langgraph-checkpoint 4.3.2, langgraph-checkpoint-postgres 3.2.1):

- **Serializer.** The default checkpoint serializer rebuilds any importable class named in the
  stored bytes, with only a warning. `JsonPlusSerializer(allowed_msgpack_modules=None)` rebuilds
  only safe built-in types.
- **Context.** A graph can take a runtime context (`context_schema`, `ainvoke(context=...)`).
  It reaches every node and is never checkpointed.
- **Durability.** `durability="exit"` also saves when the run raises. Only `sync` saves each
  node before the next one starts, which is what a killed worker needs.
- **Postgres setup.** `AsyncPostgresSaver.setup()` names its tables without a schema and takes
  no lock. Its migrations build indexes with `CREATE INDEX CONCURRENTLY`. That waits for every
  open transaction, including a second worker blocked in `pg_advisory_lock`, so a blocking lock
  around setup deadlocks. The integration test reproduced the deadlock.

## Decision
- **Module.** `urmp_control.agents.template`:
  - `AgentSpec`: agent, model alias, output token cap, task message builder, fallback,
    validators;
  - `AgentRun`: context, LLM gateway, tool caller, call context, limits, clock;
  - `AgentResult`: output, source `agent` or `fallback`, fallback reason, steps, tool calls;
  - `build_agent_graph(spec, checkpointer)`.
- **The graph and its edges are doc 10's.**
- **Checkpointed state is plain JSON.**
  - Contents: the task, encoded messages (`urmp_control.agents.messages`), the start time, the
    counters, the pending nudge or failure, and the result as a model dump.
  - The context, the gateways and the token travel as the runtime context. A resumed run gets
    fresh ones, including a fresh token.
  - The checkpointer uses the strict serializer above.
  - Doc 10's `validation_errors` list is not kept. The error goes to the model in the retry
    message, and to the fallback as its reason.
- **Thread id is `tenant:run:agent:invocation`.** Doc 10's form, with the tenant in front.
  - Before a run, the call context must match the agent context: agent, prompt version, run
    and tenant.
  - A finished invocation returns its stored result without calling the model.
  - A stored invocation asked to run a different task is a `CONFIG_INVALID` error.
- **Limits** (`settings.agents`, schema 5.1.0): `max_steps` 12, `max_tool_calls` 20,
  `wall_clock_seconds` 180.
  - **Final step:** the last step a model gets must be its submission, forced with
    `submit_result`. That is the step that reaches `max_steps`, or the first step after the
    tool calls are used up.
  - **Step and tool-call limits:** a reply asking for tool calls past either limit goes to the
    fallback without running them.
  - **Wall clock:** checked before each model call against the checkpointed start time.
  - **Tokens:** doc 10's `max_tokens_per_call` is the LLM gateway's per-invocation token budget
    (`llm.budgets.per_agent_call_tokens`, ADR-029), so the template does not repeat it.
  - **Recursion limit:** `3 * max_steps + 5`, above the most nodes a run can visit.
- **Errors in `reason`:**
  - `BUDGET_EXCEEDED`, `LLM_BLOCKED` and `LLM_REQUEST_REJECTED` (input too large included) go to
    the fallback. The reason is `CODE: message`.
  - `LLM_OUTPUT_INVALID` from the provider (a malformed tool call) counts as an invalid
    submission.
  - Retryable errors (`LLM_UNAVAILABLE`, `LLM_RECORD_UNAVAILABLE`) are raised so the activity
    retry handles them. The LLM gateway has already retried outages (ADR-029).
- **Tool calls in `act`.**
  - A model tool name maps back through the agent context. An unknown name gets an error reply
    and the gateway is not called.
  - Calls go out through `GatewayTools.call`. It returns the gateway's `ToolResult` envelope, ok
    or error.
  - Non-retryable error envelopes (such as `SCOPE_DENIED` or `AUTHZ_DENIED`) go back to the
    model as the reply.
  - A retryable one (such as `RATE_LIMITED`) raises `GATEWAY_TOOL_FAILED` with the tool error
    attached. The activity retry waits, and the checkpoint resumes at the tool call.
  - Only transport and MCP protocol failures raise gateway errors.
- **Validation in `validate`.** The submission must be exactly one `submit_result` call and no
  other call. Then come the output schema, the URL guard and the agent's validators.
  - The first three are the LLM gateway's `accept_submission`, which `invoke_structured` uses
    too. The agent's validators run after them.
  - The first failure goes back to the model, answering every call it made. The second goes to
    the fallback.
  - `invoke_structured` now also refuses a submission that comes with another call. Before, the
    extra call was left unanswered.
- **Fallback.** `spec.fallback(task, reason)` must return an instance of the agent's output
  model. Anything else is `CONFIG_INVALID`.
- **Postgres checkpoints** (`urmp_control.storage.checkpoints`):
  - LangGraph's tables live in the `control` schema, placed by the pool's `search_path`. The
    pool uses autocommit, dict rows and no prepared statements, as the saver needs.
  - `setup_checkpoints` runs after the control migrations, which create the schema. Workers take
    turns with `pg_try_advisory_lock` and a short wait between tries, holding no transaction
    while they wait.
  - Durability is `sync`.
  - Only `storage/` imports the Postgres saver, and tests enforce it.
- **Dependency.** `langchain-core` is declared directly because the template imports its
  `RunnableConfig`. LangGraph already required it.

## Consequences
- **Retries repeat the interrupted node.**
  - A crash or raise inside `reason` repeats that one model call, which is paid and recorded
    twice.
  - A retry inside `act` repeats the step's tool calls. Agents hold read tools only, so a
    repeat changes nothing.
  - Completed nodes are not repeated.
- **Time spent waiting counts against the wall clock.** The start time is checkpointed, so time
  between a crash and the activity retry is included. A long outage ends in the fallback rather
  than a fresh 180 seconds.
- **LangGraph owns its checkpoint tables.** They are migrated by LangGraph's setup, not by the
  control migration runner. Upgrading the package can change them.
- **Not built:**
  - **The Temporal activity that runs an agent.** It needs the prompt registry (doc 10, 4.4)
    to compile an agent context, and a first agent (4.3).
  - **A finding when an agent falls back.** The fallback reason is returned so the caller can
    raise one; the findings table is Phase 5.
  - **Checkpoint pruning.** Finished threads stay until a retention job removes them.
