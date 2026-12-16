# ADR-029: LLM gateway: Bedrock, budgets, guards and the llm_calls record

## Status
Accepted

Amended by [ADR-033](adr-033-untrusted-content-defence.md).

## Context
Doc 10, 4.1 asks the LLM gateway for:

- the Bedrock Converse API behind a VPC endpoint;
- alias routing (`reasoning`, `fast`, `embed`);
- structured output through a forced `submit_result` call;
- prompt caching with `cachePoint`;
- a Bedrock Guardrail that masks emails and keys, plus our own guards before and after each
  call;
- budgets per run (USD), per agent call (tokens) and per agent type (calls per run), raising
  `BUDGET_EXCEEDED`;
- backoff retries;
- an `llm_calls` record.

ADR-022 left all of this out except routing and structured output. Bedrock access is still not
available, so development keeps using Gemini.

These facts were checked against the provider docs on 2026-12-05:

- **Usage.** Bedrock's `inputTokens` leaves out cache reads and writes; the three counts add up
  to the prompt. Gemini's `cachedContentTokenCount` is part of `promptTokenCount`, and
  Gemini 2.5 and later cache implicitly, with no request change.
- **Guardrail stop reason.** A masked reply and a blocked one both stop with
  `guardrail_intervened`. Only the trace's `action` values (`ANONYMIZED`, `BLOCKED`) tell
  them apart. The trace's `match` field holds the original sensitive value.
- **What guardrails skip.** Guardrails do not evaluate tool results, tool definitions or the
  arguments of tool calls the model makes. They skip the system prompt too, unless it is
  wrapped as `guardContent`.
- **Cache minimum.** Below a model's minimum token count a cache point is ignored; the call
  still succeeds.

## Decision
- **Settings 5.0.0.**
  - A `bedrock` provider kind: `region`, a required `guardrail` (id, version),
    `endpoint_url` (the VPC interface endpoint, optional) and `read_timeout_seconds`. AWS
    credentials come from the default chain (an IAM role when deployed, an SSO profile
    locally), so there is no secret ref.
  - Each chat route needs a `price` (USD per million tokens for input, output, cache read and
    cache write). Prices change, so they live in the profile.
  - `prompt_cache: true` is allowed only on a bedrock chat route.
  - Budgets gain `per_agent_type_calls` and optional per-agent overrides.
  - New `llm.guards`: `max_input_chars` and `allowed_url_hosts`.
  - New `llm.retry`, defaulting to doc 10's values: 4 retries, base 1 s, cap 20 s.
- **Bedrock adapter** (`urmp_control.llm.bedrock`).
  - The request carries the system prompt, then a `cachePoint` when the route caches. It
    carries `toolSpec` tools, a forced `toolChoice`, and `guardrailConfig` with
    `trace: enabled`. Tool calls and replies go by `toolUseId`, and the adapter refuses one
    without an id.
  - Stop reasons:
    - `end_turn` and `stop_sequence` mean end; a reply holding a tool call means tool use.
    - `content_filtered` is `LLM_BLOCKED`.
    - `malformed_*` is `LLM_OUTPUT_INVALID`, which the structured-output retry handles.
    - `model_context_window_exceeded` is `LLM_REQUEST_REJECTED`.
    - `guardrail_intervened` with only `ANONYMIZED` actions returns the masked reply,
      marked `INTERVENED`. Any `BLOCKED` action, or no trace, is `LLM_BLOCKED`.
  - Only trace actions are read. Match values are never kept.
  - Service errors map to the taxonomy by code, then by HTTP status. The service message is
    kept, cut to 300 characters. botocore's own validation report quotes request values, so
    the adapter drops it.
  - The SDK makes one attempt per call (`total_max_attempts: 1`), because the gateway
    retries.
- **Gemini.** Implicitly cached prompt tokens are reported as cache reads, not as input.
- **Guards in the gateway** (`urmp_control.llm.guards`), run on every call:
  - **Before the call:**
    - `Untrusted(origin, text)` blocks are wrapped in
      `<untrusted_source origin="...">` tags.
    - A tag of that name inside the text loses its `<`, so the text cannot close the
      wrapper.
    - A fixed note in the system prompt says the wrapped text is data.
    - Adapters refuse an unwrapped block.
    - A request over `max_input_chars` is `LLM_INPUT_TOO_LARGE`, and nothing is sent.
  - **After a structured answer:** a URL whose host is not in `allowed_url_hosts` is refused
    like a schema error: one retry with the reason, then `LLM_OUTPUT_INVALID`. Hosts match
    exactly. The URLs themselves never go into the reason or the error.
- **Budgets** (`urmp_control.llm.budgets`).
  - They are checked before each call against what `llm_calls` already holds:
    - USD over the run;
    - model calls an agent type has sent in the run, where refused calls do not count;
    - tokens of one agent invocation, all token kinds included.
  - "Per agent call" means one agent invocation, which can make several model calls; this
    matches doc 10, 4.2's per-invocation limits.
  - Output tokens are capped at what is left of the invocation budget.
  - A spent budget raises `BUDGET_EXCEEDED` (not retried) before anything is sent.
- **Retries in the gateway.** Retryable provider failures (`LLM_UNAVAILABLE`,
  `LLM_RATE_LIMITED`) are retried with exponential backoff and full jitter. This amends
  ADR-022, which left outages to the activity retry. The activity retry still applies after
  the gateway gives up.
- **`control.llm_calls`.** One row per gateway call, whether it was sent, refused or failed:
  - ids (tenant, run, agent, invocation, prompt version);
  - alias, provider and model;
  - the four token counts and the cost;
  - latency and attempts;
  - stop reason, output hash and guardrail action;
  - `ok` or `error:<CODE>`.

  The table is append-only through triggers, like the audit ledger. If it cannot be read
  (`LLM_RECORD_UNAVAILABLE`, retryable), no call is made. If a row cannot be written, the
  call fails. The control plane gets its own Postgres schema (`control`) and migrations.
  `urmp_control.storage.migrations` follows the gateway's runner rather than importing it
  (ADR-001); a third copy moves both into a shared package.
- **Call context.** Every call names a `CallContext` (tenant, run, agent, invocation, prompt
  version). The prompt version must belong to the agent.
- **Boundaries.** Only `urmp_control/llm/bedrock.py` imports boto3 or botocore, and only
  `urmp_control/storage` imports psycopg. Tests enforce both.

## Consequences
- **Bedrock is not verified live**, because there is no AWS access yet. The unit tests run the
  adapter through botocore's `Stubber`, which checks every request against the real
  bedrock-runtime service model and every canned response against its shape.
  `tests/live/test_bedrock_live.py` covers what needs an account: a prompt through the
  guardrail, email masking, nested structured output, a tool round trip and a cache read. Run
  it with `URMP_LIVE_BEDROCK_PROFILE=<profile>`. Region choice and model availability
  (ADR-003) are checked then.
- **Guardrails cover text only.** Tool results reach the model unguarded, so the controls for
  tool data are metadata-only prompts, gateway redaction and the untrusted wrapper (doc 10,
  4.5). The Guardrail is a second layer for prompt and reply text.
- **Budgets can be overshot slightly.** Concurrent calls in one run can each pass the check
  before any of them is recorded. Overshoot is bounded by the calls in flight, each capped in
  output tokens.
- **Prices go stale.** The Gemini prices in the profiles were read on 2026-12-05. Google
  lists the `fast` model's rates up to 2026-12-31 and twice them after; the profile must be
  updated then.
- **Not built:**
  - **The `embed` route.** Bedrock embeddings use model-specific InvokeModel bodies, not
    Converse, and the vector size is the rule store's decision. This is left to the rule
    library phase.
  - **The command scan of outputs.** No output schema carries commands before Pipeline
    Translation (Track B), so this is left to doc 10, 4.5.
  - **A finding when a budget runs out.** The agent node raises it with its fallback
    (doc 10, 4.2); the findings table is Phase 5.
  - **One OpenTelemetry span per call.** The control plane has no telemetry setup yet.
- **Infrastructure, not code:** Bedrock model invocation logging to S3, the VPC endpoint and
  its policy allowing only the configured model ARNs, and the guardrail's own filter
  settings.
- **No startup runs the control migrations yet.** The control worker's startup will
  (Phase 5).
