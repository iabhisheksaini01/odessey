# ADR-018: Response shaping

## Status
Accepted

Amended by [ADR-033](adr-033-untrusted-content-defence.md).

## Context
Doc 10 (2.8) adds pipeline step 11, `shape_response`, with three rules:
- A result over 200 items or 64 KB goes to the artifact bucket, and the caller gets
  `{artifact, count, schema, sample[5]}`.
- Source free text is returned as `{"untrusted_text", "origin"}`, and agent-facing tools strip it
  by default (Phase 4.5).
- Secret-like strings are masked before results leave the gateway and before they are stored.

The doc does not say:
- how the gateway knows which part of a result is a list;
- who counts as needing free text;
- what the artifact holds or how it is named;
- where `ToolResult` carries the handle.

ADR-004 already says bulk data moves by content-addressed reference.

## Decision
- **One step for everything returned.** `ResponseShaper.shape` runs on read results, write
  results (including replayed ones) and dry-run plans. It works on the JSON form of the result
  (field aliases included) in this order:
  1. mask secrets;
  2. withhold untrusted text;
  3. check the limits.
- **Redaction.** `pipeline/redact.py` is the one home for secret patterns:
  - private key blocks (an unterminated block is masked to the end);
  - GitHub tokens (`ghp_`, `gho_`, `ghu_`, `ghs_`, `ghr_`, `github_pat_`);
  - Azure DevOps PATs (the 84-character `AZDO` form and the legacy 52-character form);
  - AWS access key ids and JWTs;
  - `password`, `pwd`, `accountkey`, `sharedaccesskey`, `client_secret` and `secret` values;
  - the password part of URL credentials;
  - `Basic` and `Bearer` values.

  The rules for masks:
  - A mask reads `[redacted:<kind>]` and is never matched again, so redaction is idempotent.
  - Pipeline variable references (`$(x)`, `${{ secrets.X }}`) are kept, because pipeline
    translation needs them.
  - Keys are not redacted.
- **Redacted output must still validate.** When masking changes a result, the result is
  validated again against its model. If it no longer fits (a mask inside a constrained field),
  the call fails with `UNREADABLE` rather than return the secret. The message names no values.
  A result that masking did not change is returned as is.
- **Errors and stored outcomes.** Error messages are masked before they reach the caller. The
  idempotent writer masks the output and error it stores in `gateway.operations`. Ledger rows
  hold no free text (tool, principal, outcome code, hashes), so nothing in them needs masking.
- **Untrusted text.** `UntrustedText {untrusted_text: str | None, origin}` is the only way a tool
  returns source free text: commit messages, PR and work item text, wiki pages, YAML comments.
  - Agent callers get `untrusted_text: null` with the origin kept, so they know text exists.
  - Workers, sandbox, service and human callers get the text.
  - An agent skill gets the text only if it is listed in the shaper's `untrusted_skills`, for
    example pipeline translation reading YAML.

  The origin cannot hold quotes, angle brackets, ampersands or control characters, because it
  is later quoted inside the `<untrusted_source origin=...>` delimiter. Using the wrapper for
  free-text fields is a review rule for tool authors. The gateway cannot tell free text from a
  name.
- **Lists.** A list output subclasses `ItemList[T]` and carries nothing but `items`; the registry
  refuses a list output with other fields, because moving the items out would lose them.
- **Data by reference.**
  - **Limits.** A list goes to the artifact bucket when it has more than 200 items or its JSON
    is over 64 KB. Any other result goes when it is over 64 KB, as one record.
  - **Artifact format.** The artifact is gzip JSONL, one canonical-JSON line per item. It is
    written with `mtime=0` so the same content gives the same bytes.
  - **Key and hash.** The key is `{run_id}/{tool}/{sha256 of the bytes}.jsonl.gz`.
    `ArtifactRef.sha256` is the same digest, so a reader checks it before decompressing
    (ADR-004).
  - **Caller and ledger.** The caller gets an `ArtifactHandle` in `ToolResult.artifact`, and the
    ledger row gets `s3://bucket/key`.
  - **Contents per caller.** Artifacts are shaped per caller like inline results, so an agent's
    artifact has untrusted text withheld too.
- **Handle.** `ArtifactHandle {artifact, count, item_schema, sample}`:
  - `artifact.records` must equal `count`.
  - The sample holds up to 5 items and stays under 64 KB, so a few very large items do not
    rebuild the oversized response.
  - The doc's `schema` is named `item_schema`, because `schema` shadows a pydantic attribute. It
    points into the tool listing: `<tool>#/output/items`, `<tool>#/output` or `<tool>#/dry_run`.
- **ToolResult.** `ToolResult.artifact` changes from `ArtifactRef` to `ArtifactHandle`. An ok
  result carries exactly one of `data` or `artifact`. `ToolResult` is not an exported schema, so
  no version changes. `ArtifactHandle` and `UntrustedText` are exported at 1.0.0.
- **Store.**
  - `ArtifactStore` has two implementations: `S3ArtifactStore` (boto3 in a worker thread; S3 in
    AWS, RustFS locally) and an in-memory one for tests.
  - A store failure is `PROVIDER_5XX` (retryable): a retried read runs again, and a retried
    write replays its stored output and tries the put again.
  - The S3 client is built in the composition root that comes with the MCP server (2.11).

## Consequences
- The ledger can record `error:PROVIDER_5XX` for a write that succeeded, if the artifact put
  fails afterwards. The operations table still says succeeded, and the retry returns it.
- Pattern redaction has false positives (a 52-character lower-case base32 word) and misses
  secrets with no known shape. Bedrock Guardrail masking (Phase 4) is the second layer for
  prompts.
- The control plane will need the same patterns for its own logs. When it does, the module
  moves to `urmp_contracts` instead of being copied.
- Each tool's output schema in the MCP listing (2.11) must allow `ArtifactHandle` in place of
  the output.
