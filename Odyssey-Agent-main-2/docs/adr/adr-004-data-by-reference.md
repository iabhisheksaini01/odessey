# ADR-004: Bulk data moves by reference

## Status
Accepted

## Context
Discovery produces large data: full inventories, ACL dumps, work item exports, repo archives. Temporal
payloads have size limits and every payload is stored in workflow history. Model context is limited
and priced per token. Raw provider data can also contain secrets and personal data.

## Decision
- Bulk data is written to object storage (S3, MinIO locally) under a content-addressed key, with
  its SHA-256 hash.
- Workflows, activities, agent state and prompts carry only references (key and hash) plus short
  summaries.
- Bulk data never goes through a model. An agent that needs detail calls a read tool for a narrow
  slice.
- Readers check the hash before using referenced data.

## Consequences
- Workflow history stays small and replay stays fast.
- Model cost is bounded by summaries, not by org size.
- The platform needs retention and access rules for the artifact bucket.
- Debugging needs a tool to fetch an artifact by reference.
