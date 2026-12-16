---
entity: identity.user
provider: azure-devops
domain: identity
version: 0.1.0
extract_mode: deterministic
volume_hint: "per organization: 1-5000 people"
unreadable_policy: checklist
canonical: identity
schema: schema.json
tools: tools.yaml
extractor: extract.yaml
# A person is unique within their identity provider (Entra or Microsoft account).
ids:
  scope: $.origin
  source_id: $.origin_id
---
# Users (Azure DevOps)

## What exists
The people of the organization. `ado.graph.list_users` returns every Entra (`aad`) and Microsoft
account (`msa`) user with display name, principal name, mail address, origin and origin id, and
the directory's user type (`metaType`): `member` or `guest`.

- **Service identities** (project build services, service principals) are other Graph subject
  types and are not listed; the identity.service-account skill reads them.
- **Access level** (Stakeholder, Basic, Basic + Test Plans) is the entitlement skill's.
- Users are org-level: the skill runs once per run, not per project.

## How to extract
1. Call `ado.graph.list_users()` once. It pages with a continuation token.
2. Map each user with `mappings/ado__canonical/user.map.yaml`.

## Gotchas
- Graph leaves `metaType` out for some users, and the entitlements API says no more. Such a user
  has kind `unknown`: a human decides member or guest before the GitHub plan. Never infer it
  from the name, the mail domain or the principal name.
- Names and mail addresses are personal data. They go into records because identity mapping
  needs them; logs and prompts carry ids only.
- A Microsoft account has no Entra directory id.

## Output contract
`records`: one canonical `identity` per person, matching `schema.json`. Every value comes from a
tool response.
