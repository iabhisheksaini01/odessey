---
entity: work-tracking.issue-type
provider: github
domain: work-tracking
version: 0.1.0
tools: tools.yaml
# ADO work item types become organization issue types (doc 10, 12.3; ADR-069).
carries: [work_item_type]
# A type is matched by name. Its color is not compared: a type the organization has under that
# name (GitHub's Task, Bug and Feature are in every organization) is kept with its own color.
similarity:
  identity_key: [name]
  ignore_fields: [id, color]
# The organization has the type, disabled.
conflict_options:
  - { key: enable_theirs, text: "Keep their issue type and enable it.", effect: update_existing, default: true }
  - { key: leave_theirs, text: "Leave their issue type as it is.", effect: none }
# Doc 10, 12.3's L1: issue types exist before any issue is created with one.
operations:
  level: 1
  tools:
    create: github.issue_types.put
    update: github.issue_types.put
---
# Issue types (GitHub)

## What exists
An organization has issue types every repository's issues can use: a name, an optional color
(gray, blue, green, yellow, orange, red, pink or purple), an optional description, and whether it
is enabled. GitHub creates Task, Bug and Feature in every organization; they can be edited,
disabled or deleted.

## How an ADO work item type lowers
- A standard type, enabled, becomes an issue type of its name with the nearest GitHub color.
- ADO's hidden types and Test Plans' types are not planned with on GitHub: kept in ADO.
- A type disabled in ADO is not created.
- One project's types and another's with the same name are one issue type.
- States are not issue types: an issue is open or closed, and a project's status field carries
  the rest when boards are migrated.

## Gotchas
- An organization can have at most 25 issue types; GitHub refuses one more with 422, and the
  operation then waits for a human.
- The platform never sets a description, so one GitHub or a person wrote is kept.
- Creating and updating need the App's organization permission "Issue types: write".

## How to read
`github.issue_types.list` with the organization returns every issue type with its color and
whether it is enabled.
