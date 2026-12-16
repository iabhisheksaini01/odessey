---
entity: governance.custom-property
provider: github
domain: governance
version: 0.4.0
tools: tools.yaml
# Repositories carry the source project in a custom property (doc 10, 6.3 and 9.1; ADR-043,
# ADR-055).
carries: [repository]
similarity:
  identity_key: [property_name]
  normalize:
    - sort: allowed_values
  equivalent_when: ["allowed_values is a superset of the desired values"]
  equivalent:
    - { kind: superset, path: allowed_values }
# Doc 10, 9.2's options when the property exists with another definition (ADR-056).
conflict_options:
  - { key: extend_values, text: "Keep the property and add the values we need.", effect: update_existing, default: true }
  - { key: use_other_name, text: "Define our property under another name.", effect: create_renamed }
# Doc 10, 10.1's levels (ADR-057): property definitions at L1, before any repository holds values.
operations:
  level: 1
  tools:
    create: github.custom_properties.put
    update: github.custom_properties.put
  rename: { paths: [property_name], suffix: -ado }
---
# Organization custom properties (GitHub)

## What exists
A custom property is defined once per organization: a name, a type (`string`,
`single_select`, `multi_select`, `true_false`, `url`), allowed values for a select, a default,
whether it is required and who may set it. Repositories then carry values.

## How to read
`github.custom_properties.get_schema` with the organization returns every definition. The values
on each repository come with `github.repos.list`.

## Gotchas
- A PUT replaces the whole definition; a field left out falls back to its default.
- Removing an allowed value clears it on every repository that holds it, so a superset is kept.

## Output contract
No records. The snapshot stores each definition with its fingerprint.
