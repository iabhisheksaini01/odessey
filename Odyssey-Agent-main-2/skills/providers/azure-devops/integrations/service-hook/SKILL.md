---
entity: integrations.service-hook
provider: azure-devops
domain: integrations
version: 0.1.0
extract_mode: deterministic
volume_hint: "per organization: 0-50 subscriptions, one read"
unreadable_policy: checklist
canonical: service_hook
schema: schema.json
tools: tools.yaml
extractor: extract.yaml
# A subscription is unique by its id within the organization.
ids:
  scope: $.publisher_id
  source_id: $.id
# Asked only when the service hooks API refuses the run's credential (ADR-049).
checklist:
  - key: inventory
    when: unreadable
    question: >-
      The service hooks API refused the run's credential, so the organization's service hooks are
      not inventoried and no GitHub webhook replaces them. A Project Collection Administrator
      lists them under Project settings > Service hooks in each project and attaches the list to
      the run before plan approval.
    choices: [exported, not_applicable]
    blocking: false
---
# Service hooks (Azure DevOps)

## What exists
A service hook subscription sends an event (a push, a pull request created, a work item
created) to a consumer: a web hook URL, Teams, Slack, a build server. `ado.hooks.list_subscriptions`
returns every subscription with its event, consumer and action, status, and filters: the
project, the repository and branch for git events, and the names of any other filters.

- **Web hooks** (`webHooks` / `httpRequest`) post JSON to a URL. GitHub webhooks do the same, so
  each becomes a GitHub webhook to the same receiver, with a new secret (ADR-076).
- **Other consumers** have no rule: they go to the mapping queue.
- **Status**: only `enabled` subscriptions send events; the others are recorded with
  `enabled: false`.

## How to extract
1. Call `ado.hooks.list_subscriptions()` once per run. Subscriptions are org-level.
2. Map each subscription with `mappings/ado__canonical/service-hook.map.yaml`.

## Gotchas
- The receiver URL's path and query can carry a token, so the tool reads only its scheme and
  host. The GitHub webhook tool reads the whole URL by subscription id inside the gateway when
  it creates the webhook; the URL is never stored, planned or logged.
- ADO never returns a web hook's basic-auth password or custom header values, and the tool
  reads only the names of the consumer inputs that are set.
- Who created or changed a subscription is left out (people).
- The list is one response; the API does not page.
- Project and repository filters hold ids; the tool names them (one projects listing, and one
  read per repository filter). A filter on a repository deleted since has no name.

## Output contract
`records`: one canonical `service_hook` per web hook subscription, matching `schema.json`. Every
value comes from a tool response.
