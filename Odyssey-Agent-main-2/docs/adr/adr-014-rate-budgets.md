# ADR-014: Rate budgets in Redis

## Status
Accepted

## Context
Doc 10 (2.5) gives rate limits per provider in `limits.yaml`, keeps token buckets in Redis keyed
provider × credential × endpoint class, corrects them from response headers, and has the gateway
return `RATE_LIMITED` with a retry delay instead of sleeping. Pipeline step 7 takes the budget once
per tool call. The doc does not say how a tool call that pages through many requests is counted,
how concurrency limits survive a crash, or how buckets stay consistent across gateway replicas.

## Decision
- **Per provider request, not per tool call.** A read tool can page through hundreds of
  requests, and each one costs ADO TSTUs or GitHub points. The limiter is taken and released
  around every HTTP request; 2c's HTTP client does this, so step 7 runs inside step 10. A
  `RATE_LIMITED` in the middle of paging fails the tool call, and the caller retries the whole
  call after the delay; reads are safe to repeat.
- **One budget document per credential.** ADO's TSTU window, GitHub's primary limit and GitHub's
  secondary limits all apply to the identity, not to an endpoint class. So each credential
  purpose (`ado.api`, `github.api`, `github.gei`) has one JSON document in Redis
  (`urmp:rate:<purpose>`), and endpoint classes are entries inside it. One key means one atomic
  update per request.
- **Logic in Python, atomicity from Redis.** Each update is a WATCH/MULTI transaction around a
  pure Python function, so the budget rules exist once and are unit tested without Redis.
  Coroutines in one process queue on a local lock first; WATCH only settles races between
  replicas. After 20 lost races the request gets `RATE_LIMITED` with a 1-second delay.
- **Concurrency as leases.** Each granted request holds a lease that expires after 120 seconds,
  so a crashed call cannot hold a slot for ever.
- **ADO.** Endpoint class weights stand in for TSTUs, which are not known in advance, against a
  budget of 180 per 300 seconds. `Retry-After` parks the whole credential, a 429 without it
  parks for `park_default_seconds` (60, a field the doc only had for GitHub),
  `X-RateLimit-Remaining` over `X-RateLimit-Limit` scales the budget down, and a positive
  `X-RateLimit-Delay` drains it.
- **GitHub.** The primary limit is taken from `x-ratelimit-*` headers per resource (`core`,
  `graphql`) and counted down locally between responses; before the first response it is not
  enforced. GraphQL cost is corrected the same way, so the doc's `weight: from_cost` becomes
  `resource: graphql`. Writes also use a 60-per-minute content-creation bucket, and at most 10
  requests are in flight. Secondary limits follow GitHub's guidance: honour `retry-after`; if
  `x-ratelimit-remaining` is 0, wait for the reset; otherwise park for 60 seconds. A 403 is a
  rate limit only when the HTTP client finds a rate-limit message in the body; otherwise it is a
  permission error and parks nothing.
- **Config.** `limits.yaml` ships inside the package (`urmp_gateway/config/`); the doc's path is
  outside the package and would not be installed. The doc's header-name lists are left out,
  because the code reads fixed provider headers. Endpoint class names must start with their
  provider, and a weight cannot exceed the budget. At startup, every registered tool's endpoint
  class must have limits.
- **Time.** Budgets use the gateway clock; replicas are expected to run NTP.

## Consequences
- The limiter is not called yet; 2c's HTTP client wires it in.
- A Redis outage currently surfaces as an internal error. The HTTP client should map it to a
  retryable error.
- The Temporal side (a retryable activity error carrying the delay) arrives with the worker.
- With one key per credential, all requests for that credential serialize on one Redis key. That
  is fine at POC rates; a Lua script would be the next step if it is not.
