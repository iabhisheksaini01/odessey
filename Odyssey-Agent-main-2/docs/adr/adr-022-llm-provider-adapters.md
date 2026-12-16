# ADR-022: Provider-neutral LLM gateway with pluggable adapters

## Status
Accepted

Amended by [ADR-029](adr-029-llm-gateway-bedrock-budgets-guards.md) and
[ADR-035](adr-035-discovery-workflows.md).

## Context
ADR-003 put every model call behind `urmp_control.llm` and fixed the provider as AWS Bedrock.
The profile carried Bedrock model IDs and a guardrail as `${VAR}` placeholders, so the gateway
refused to start without four `BEDROCK_*` variables, although it never calls a model.

Bedrock access is not available yet. Development uses Gemini API keys from Google AI Studio, and
the team expects other providers later (Vertex AI, Bedrock), possibly several at once with a
different provider per alias.

ADR-007 lets only the gateway and the worker resolve secrets. A model provider key is a secret
that the control plane needs.

## Decision
- **Settings (schema 3.0.0).** `llm.providers` names one or more provider accounts. Each has a
  `kind` that picks the adapter and its own settings (for `gemini`, an `api_key_ref`). Each alias
  in `llm.models` is a route: a provider name and a model ID. Model IDs are literal values in the
  profile, not placeholders. A route that names an unknown provider is a config error. A kind is
  accepted only once its adapter exists. `region` and `guardrail` are dropped until an adapter
  needs them.
- **Neutral types.** `urmp_control.llm.types` defines messages made of text, tool-call and
  tool-reply blocks, tool definitions, a request and a response with text, tool calls, stop
  reason, usage and the model that answered. Text and tool calls carry an optional opaque
  `signature`, which an adapter sends back unchanged on the next turn (Gemini thought
  signatures).
- **Adapters.** An adapter implements `ChatProvider.chat(model, request)`. It translates to one
  provider's wire format and maps that provider's failures to the error taxonomy:
  `LLM_UNAVAILABLE` and `LLM_RATE_LIMITED` (retryable), `LLM_REQUEST_REJECTED`, `LLM_BLOCKED`,
  `LLM_OUTPUT_INVALID`, and `CREDENTIAL_REJECTED` for 401 and 403. Raw httpx errors never leave
  an adapter.
- **Gemini first.** `GeminiChat` calls `generateContent` on the Gemini API with httpx. The key goes
  in the `x-goog-api-key` header, never the URL. Unknown response fields are ignored; the fields
  read are validated. Temperature is sent only when a caller sets it. Provider error messages are
  kept, cut to 300 characters, with the key scrubbed.
- **Registry.** `urmp_control.llm.providers.ADAPTERS` maps a kind to an adapter factory, and
  `llm_gateway_from_settings` builds one adapter per provider account and routes the aliases. A
  new provider is a settings model, an adapter module and one registry entry.
- **Structured output.** `LlmGateway.invoke_structured` adds a forced `submit_result` tool whose
  schema is the output model's JSON schema. It validates the call, retries once with the
  validation error (as a tool reply to each call, or a user message when there was none), then
  raises `LLM_OUTPUT_INVALID`. Provider outages are not retried there; the caller's activity
  retry handles them.
- **Secrets.** This amends ADR-007: `urmp-control` may depend on `urmp-secrets`, and only modules
  under `urmp_control/llm/` may import it. A test enforces both. The key is resolved at each call
  (in a thread, since a backend may block), so the gateway and the control plane start without
  it and a rotated key needs no restart.
- **Chat only.** The gateway routes `reasoning` and `fast`. The `embed` route is validated in
  settings, but no embedding call exists yet.

## Consequences
- The gateway profile loads with no LLM variables set. `GEMINI_API_KEY` is needed only when a
  model is called.
- Switching an alias to another model or provider is a profile change.
- Not built yet, and required before agents run in production: the `llm_calls` record, token and
  cost budgets, guardrails, embeddings, and caching of resolved keys (each call reads the secret
  store once). They belong in `urmp_control.llm`, not in callers.
- The Gemini unit tests use hand-built responses that follow the documented shape.
  `tests/live/test_gemini_live.py` checks the same paths against the real API: a prompt, a
  nested structured output (Gemini accepts pydantic's `$defs` and `$ref` in
  `parametersJsonSchema`), and a tool call round trip with ids and signatures. It passed on
  2026-12-04 with `gemini-4-hydrogen` and `gemini-3.6-flash`. On that key, `gemini-4-carbon` and
  `gemini-4-neon` had no quota (429), and `gemini-3.7-flash` and `gemini-3.8-flash` did not answer
  within 60 seconds.
- Gemini returns 503 under high demand. The adapter reports it as retryable `LLM_UNAVAILABLE`;
  callers retry in their activity.
- Bedrock and Vertex AI need their own adapters and settings kinds. ADR-003's Bedrock-specific
  decisions (Converse API, guardrails, VPC endpoint, region) apply when the Bedrock adapter is
  built.
