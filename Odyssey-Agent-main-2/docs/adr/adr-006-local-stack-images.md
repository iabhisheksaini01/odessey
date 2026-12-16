# ADR-006: Local stack uses RustFS and a separate Temporal schema job

## Status
Accepted

## Context
The design excerpt for the local stack names `minio/minio` for object storage and
`temporalio/auto-setup` for Temporal. When the stack was built (December 2026):

- MinIO no longer publishes images on Docker Hub or quay.io.
- `temporalio/auto-setup` stopped at 1.29. The current server is 1.32, published as
  `temporalio/server`, which does not create its schema or a namespace.
- Jaeger 1.x all-in-one is end of life. Jaeger 2.x accepts OTLP directly.

## Decision
- Object storage for local development is RustFS (`rustfs/rustfs`, Apache-2.0, S3 compatible,
  supports versioning and Object Lock). The compose service is named `object-store`, so code and
  config refer to the role, not the product. Deployed environments use AWS S3.
- Temporal runs as `temporalio/server` configured through environment variables. Two one-shot
  jobs on `temporalio/admin-tools` apply the schema (`temporal-sql-tool update-schema`) and
  register the `urmp` namespace. Both are safe to re-run.
- Postgres has separate roles: `urmp` owns the app database (with pgvector), `temporal` owns the
  Temporal databases.
- Tracing uses the OpenTelemetry Collector and Jaeger 2.x.
- Every image is pinned to an explicit version, every port binds to 127.0.0.1 and every secret
  comes from `deploy/local/.env`. Unit tests check these rules.
- The gateway, control, worker and API containers are added in the phases that create their code.

## Consequences
- Code must use only the S3 API, with no RustFS- or MinIO-specific calls, so the same code runs on
  AWS S3.
- Temporal upgrades mean bumping both `server` and `admin-tools` to the same version.
- RustFS is younger than MinIO. If it causes problems, SeaweedFS is the fallback. The swap changes
  one compose service.
