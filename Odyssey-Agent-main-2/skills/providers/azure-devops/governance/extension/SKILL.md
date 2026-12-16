---
entity: governance.extension
provider: azure-devops
domain: governance
version: 0.1.0
extract_mode: deterministic
volume_hint: "per organization: 20-80 extensions, most of them built in"
unreadable_policy: checklist
canonical: extension
schema: schema.json
tools: tools.yaml
extractor: extract.yaml
# An extension is unique by publisher and id within the organization.
ids:
  scope: $.publisher_id
  source_id: $.extension_id
---
# Installed extensions (Azure DevOps)

## What exists
Extensions add tasks, widgets, service hooks and pages to the organization.
`ado.extensions.list_installed` returns every installed extension with its publisher, id, name,
version, flags, install flags and the OAuth scopes the organization granted it.

- **Built-in extensions** (flag `builtIn`) are installed by the platform in every organization:
  Microsoft's own features such as Pipelines, Wiki search or Service hooks. They are recorded
  with `built_in: true`; the GitHub plan does not need an app for them.
- **Marketplace extensions** the organization installed, such as a code quality scanner. In
  GitHub they become GitHub Apps or Actions, or a gap a human decides on.
- **Disabled** extensions carry `disabled` in their install flags.

## How to extract
1. Call `ado.extensions.list_installed()` once per run. Extensions are org-level.
2. Map each extension with `mappings/ado__canonical/extension.map.yaml`.

## Gotchas
- The extension management API answers 400 to api-version 7.1; only 7.1-preview.1 is served.
- Scopes say what the extension may do in the organization (read code, run builds); keep them
  for the security review of its GitHub replacement.
- Never decide whether an extension matters by its name or publisher: the flags decide built in
  or not, and a human decides what replaces a marketplace extension.

## Output contract
`records`: one canonical `extension` per installed extension, matching `schema.json`. Every
value comes from a tool response.
