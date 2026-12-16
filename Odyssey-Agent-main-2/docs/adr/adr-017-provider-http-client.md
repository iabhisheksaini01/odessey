# ADR-017: Provider HTTP client

## Status
Accepted

## Context
The credentials broker (ADR-013), the rate limiter (ADR-014) and the provider failure kinds of
the write path (ADR-016) all meet at the provider request. The coding standards put the HTTP
client, pagination and rate-limit headers in one toolbox base. Doc 10 (2.2) shows tools calling
`ctx.github.post(...)`, and 2.10 says each ADO tool pins its `api-version`. ADO and GitHub
differ in hosts, pagination and how they report rate limits and existing objects.

## Decision
- **One request path.** `ProviderHttp.send` does the following for every request:
  1. takes a rate budget;
  2. gets the credential from the broker;
  3. sends the request;
  4. releases the budget with the response headers;
  5. classifies the response.

  The client never retries or sleeps. Retryable codes go back to the caller, which is Temporal
  for workers (doc 10, 2.5).
- **Classification.**

  | Response | Failure kind | Code |
  |---|---|---|
  | accepted 2xx | none | none |
  | rate limited (429; GitHub 403 with a rate-limit body or `x-ratelimit-remaining: 0`) | rate_limited | `RATE_LIMITED` |
  | 404 | rejected | `NOT_FOUND` |
  | 409; ADO `typeKey` containing `AlreadyExists`; GitHub 422 `already_exists` | already_exists | `CONFLICT` |
  | 5xx, timeout, connection error or reset | uncertain | `PROVIDER_5XX` |
  | anything else (3xx, 400, 401, 403, other 422, ADO 203) | rejected | `PROVIDER_REJECTED` |

  The retry delay comes from `Retry-After`, then `x-ratelimit-reset`, then 60 seconds. Messages
  carry the method, path and status, never the body or credentials. Transport errors are not
  chained, because the request attached to them carries the `Authorization` header.
- **Credentials.** A credential that is not permitted for the tool is `AUTHZ_DENIED`. A rejected
  credential is `PROVIDER_REJECTED`, and an unavailable one is `PROVIDER_5XX`. Nothing is sent
  in these cases. A write records them as ambiguous, not failed, so fixing the credential and
  retrying works: read-back finds nothing and the write is sent.
- **Releasing the budget.** A failed release is ignored. The lease expires on its own, and a
  request that already reached the provider must not turn into an error.
- **Redis outage.** The budget store reports an unreachable Redis as `RATE_LIMITED` with a
  5-second delay. Nothing has been sent, so a write records a safe `deferred`. The production
  Redis client's own retry settings belong to the composition root.
- **ADO.**
  - Requests go to `https://<host>/<org><path>`, where the host comes from an allow-list
    (`dev.azure.com`, `vssps`, `vsaex`, `feeds`, `analytics`, `auditservice`, `extmgmt`).
  - Every request must carry `api-version`, except Analytics OData, which is versioned in its
    path.
  - ADO answers a PAT it does not accept with 203 and an HTML sign-in page, so a 203 or an HTML
    body is a rejection, not a success.
  - Pages follow the `x-ms-continuationtoken` header.
- **GitHub.** Requests go to `https://api.github.com` with the API version header. Pages follow
  the `Link` header, and a next link outside `api.github.com/` is refused.
- **Paths.** A path must be absolute, with no query, fragment, whitespace or leading `//`.
  Query strings go in `params`, so a path cannot redirect a request.
- **Paging is exhaustive.** `pages()` stops at `max_pages` (default 1000) with `UNREADABLE`
  rather than return a partial list.
- **Tool context.** `ToolContext` carries the tool name, its endpoint class and the provider
  clients. `ctx.ado` and `ctx.github` return a session bound to that tool. A tool can only reach
  the provider its endpoint class names, so a GitHub tool cannot call ADO. Planners and
  read-back only read, so they run under the read-back tool's endpoint class. A write's
  planning reads therefore do not use GitHub's content-creation limit.

## Consequences
- Toolboxes get JSON through `ProviderResponse.json()`, which raises `UNREADABLE` on bad JSON.
- GraphQL errors returned with a 200 are not classified yet. They come with the first GraphQL
  tool.
- A 401 does not evict the cached credential. A rotated PAT is picked up within 15 minutes
  (ADR-013).
