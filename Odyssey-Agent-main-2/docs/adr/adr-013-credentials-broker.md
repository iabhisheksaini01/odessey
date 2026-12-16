# ADR-013: Gateway credentials broker

## Status
Accepted

## Context
Doc 10 (2.4) lists a credential for each provider and purpose: an ADO PAT for the POC (an Entra
service principal later), a GitHub App installation token refreshed at 50 minutes, a GEI PAT used
only by the bulk GEI tools, and IAM roles for Bedrock, S3 and KMS. The coding standards make the
gateway credentials broker the only place that resolves secret refs. The doc does not say how
credentials are cached, how a tool asks for one, or how provider failures map to errors.

## Decision
- **Scope.** The broker serves three purposes: `ado.api` (the ADO PAT), `github.api` (the GitHub
  App installation token) and `github.gei` (the GEI PAT). Bedrock, S3 and KMS use IAM roles
  through the AWS default credential chain in the services that call them; they hold no secret
  refs and do not pass through the broker. ADO token-admin and Entra service principals are not
  needed for the POC and come later as new credential sources.
- **Purpose follows the tool name.** A tool asks for a purpose and gives its own name. `ado.api`
  goes to `ado.*` and `bulk.*` tools, `github.api` to `github.*` and `bulk.*` tools, and
  `github.gei` only to `bulk.gei.*` tools. Anything else is refused with
  `CREDENTIAL_NOT_PERMITTED`.
- **Caching.** Each credential is cached until its refresh time. Installation tokens refresh ten
  minutes before they expire. PATs have no expiry, so the broker reads them again every 15
  minutes to pick up a rotated PAT without a restart. A per-purpose lock means concurrent
  requests fetch once. A failed fetch is not cached.
- **GitHub App tokens.** The broker signs a 9-minute RS256 app JWT, with `iat` set 60 seconds
  early for clock drift. It looks up the installation for the target org once, then posts for an
  installation token. A rejected token request clears the cached installation id, so a
  reinstalled app is found again.
- **Errors.** Rejections (other 4xx, or an unusable private key) raise `CREDENTIAL_REJECTED`,
  which is not retryable. Server errors, rate limits (429, and 403 with
  `x-ratelimit-remaining: 0`), network failures and unexpected responses raise
  `CREDENTIAL_UNAVAILABLE`, which is retryable. Errors never chain the underlying exception: the
  request carries the app JWT, the response body carries the token, and key parse errors can
  quote the key.
- **Open response models.** The two GitHub response models read only `id`, `token` and
  `expires_at`, and ignore other fields. This departs from the rule that provider responses use
  closed models: GitHub adds fields to these responses, and a new field must not stop the
  gateway from getting a token. Toolbox response models stay closed.
- **Blocking backends.** Secret backends are synchronous (boto3), so the broker calls them in a
  worker thread.

## Consequences
- 2c's HTTP client gets the `Authorization` header from the broker per call. Until then, nothing
  in the request pipeline uses the broker.
- The GitHub App path is tested against recorded-shape fakes only. It runs live once the target
  trial org and app exist.
- Adding the Entra service principal means adding one credential source; tools do not change.
