# ADR-042: Model rate limits in the LLM gateway

## Status
Accepted

## Context
Live runs on Gemini failed now and then during 6.2. Google's rate limits page (read 2026-12-06,
now on AI Studio) says:

- limits are requests per minute (RPM), input tokens per minute (TPM) and requests per day
  (RPD), per model;
- they apply per Google Cloud project, not per API key, so every worker and test on one key
  shares them;
- RPD resets at midnight Pacific time;
- a limit that is hit returns `429 RESOURCE_EXHAUSTED`;
- preview models get stricter limits, and an account's numbers are shown only in AI Studio.

Until now the LLM gateway (ADR-029) retried a 429 like an outage: 4 retries with jittered
backoff, about 15 seconds in all. A per-minute limit can need up to 60 seconds, so the retries ran
out and agents fell back to their catalog answers. Nothing paced requests either: discovery runs
agents for several projects at once, which can pass the RPM limit at the start.

## Decision
- **Pacing:** a model alias may name `rpm` in the profile (`llm.models.<alias>.rpm`), the
  account's requests per minute for that model. The gateway keeps one pacer per provider model,
  since a quota counts the model's requests whichever alias sent them. A request that finds the
  last 60 seconds full waits until the oldest request leaves the window; waiters go in turn. A
  model without `rpm` is not paced. Settings schema 6.3.0.
- **A wait the provider names:** the Gemini adapter reads `google.rpc.RetryInfo.retryDelay`
  (such as `37s`) from a 429 into `LlmRateLimitedError.retry_after_seconds`. The gateway waits
  that long and retries, within `max_retries`. A wait longer than
  `llm.retry.max_rate_wait_seconds` (60) is not waited: the error goes to the caller at once, as a
  used-up daily quota should. A 429 that names no wait keeps the jittered backoff.
- **Example profile:** both chat aliases name `rpm: 5`, a conservative placeholder until the
  account's numbers are read from https://aistudio.google.com/rate-limit.

## Consequences
- The pacer counts requests in one process. One control worker is the POC's setup, so its count
  is the project's. With more workers on one project, each paces itself, the sum can pass the
  limit, and the 429 wait above absorbs the rest. A shared count (Redis, as the MCP gateway's
  budgets in ADR-014) is the next step when a second worker exists. The control plane has no
  Redis client yet.
- TPM and RPD are not counted ahead. A TPM 429 is waited out like any other; an RPD 429 names a
  wait longer than 60 seconds, so it reaches the caller.
- A pacing wait counts toward the activity's attempt timeout. At 5 RPM the longest wait is 60
  seconds; the profile's 600-second attempts cover it.
- That Gemini sends `RetryInfo` on a 429 is not in the rate limits page. The adapter reads it
  when present and does without it otherwise. No live 429 has been recorded yet.
- Amends [ADR-029](adr-029-llm-gateway-bedrock-budgets-guards.md) (retries of a rate limit).
