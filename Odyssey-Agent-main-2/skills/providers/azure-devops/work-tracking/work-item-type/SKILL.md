---
entity: work-tracking.work-item-type
provider: azure-devops
domain: work-tracking
version: 0.1.0
extract_mode: deterministic
volume_hint: "per project: 10-30 types"
unreadable_policy: checklist
canonical: work_item_type
schema: schema.json
tools: tools.yaml
extractor: extract.yaml
# A type is one project's view of its process's type: the reference name is unique per project.
ids:
  scope: $.call.project
  source_id: $.reference_name
---
# Work item types (Azure DevOps)

## What exists
A work item type is a kind of work a project plans with: Epic, Feature, User Story, Bug, Task,
and any type an inherited process adds (such as Incident). Each has states, grouped into ADO's
state categories (Proposed, In Progress, Resolved, Completed, Removed). A project's types come
from its process; `ado.wit.list_work_item_types` returns the ones the project uses.

- ADO keeps internal types too, in its hidden category (code review, feedback, shared steps and
  parameters, test plans and suites), and Test Plans' types (test case, test plan, test suite).
  The tool marks them `hidden` or `test`; neither is planned with on GitHub.
- On GitHub a standard type becomes an organization issue type (ADR-069); its states are carried
  by the issue's open or closed state and, later, by a project's status field.

## How to extract
1. Call `ado.wit.list_work_item_types(project)` once per project. It reads the project's types
   and ADO's type categories, and leaves out the form layout, field list and transitions.
2. Map each type with `mappings/ado__canonical/work-item-type.map.yaml`.

## Gotchas
- Two projects on one process list the same types: each project's record is its own; the
  target keeps one organization issue type per name.
- A disabled type is still listed; it is recorded as disabled and not created on GitHub.
- The description is free text and is not read into the record.

## Output contract
One `work_item_type` record per type the project lists, with its category and states.
