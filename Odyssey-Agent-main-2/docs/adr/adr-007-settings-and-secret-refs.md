# ADR-007: Settings profiles and secret references

## Status
Accepted

Amended by [ADR-022](adr-022-llm-provider-adapters.md).

## Context
Every service reads the same settings: source and target orgs, model aliases, budgets, storage and
the gateway allow-list. Credentials must never sit in settings files, logs or error messages, and
the design limits secret resolution to the gateway's credentials broker and the data-plane worker.
The design names pydantic-settings for typed settings.

## Decision
- **Profiles.** One YAML profile per environment in `config/profiles/`. The repo holds
  `example.yaml` with placeholder names. Real profiles are `*.local.yaml` and are git-ignored.
- **Loading.** `urmp_contracts.settings.load_settings(path, environ)` reads the profile, fills
  `${VAR}` placeholders from the `environ` mapping it is given, and validates the result into
  frozen pydantic models that reject unknown fields. Plain pydantic is used, not pydantic-settings:
  a profile is the single source of values, and an explicit `environ` argument keeps loading
  testable without touching the process environment.
- **Secret references.** Credentials appear only as `secret://<backend>/<path>`
  (`urmp_contracts.secret_ref.SecretRef`). Backends: `aws-sm` (AWS Secrets Manager, deployed
  environments) and `env` (an environment variable, local development only).
- **Resolution.** `resolve_secret_ref` and the backends live in a separate library package,
  `urmp-secrets`. Only `urmp-gateway` and `urmp-worker` may depend on it; the dependency-boundary
  unit test enforces this at manifest and import level. Resolved values are `SecretStr`.
- **No echo.** Settings errors report the field path and the rule, never the input value. The
  pydantic error is not chained, because its text contains input values. Secret errors name the
  ref, never the value.
- **Errors.** Config and secret errors carry a code and a retryable flag
  (`urmp_contracts.errors`). Only an unreachable or throttled secret store is retryable.
- **Scopes.** A profile is rejected if its source or target org is missing from
  `gateway.allowed_scopes`. The gateway still enforces the allow-list on every call (ADR-001).

## Consequences
- A new deployable that needs credentials must be added to the boundary rule on purpose.
- Deployed profiles must use `aws-sm` refs. A check that refuses `env` refs outside local
  development comes with the deployment profiles.
- Secret caching and rotation belong to the gateway credentials broker (Phase 2), not to the
  resolver.
