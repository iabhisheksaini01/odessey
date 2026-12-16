---
entity: integrations.webhook
provider: github
domain: integrations
version: 0.1.0
tools: tools.yaml
# A webhook to the receiver of an ADO web hook subscription (doc 10, 12.3 L9; ADR-076).
carries: [service_hook]
similarity:
  identity_key: [repository, target_host, events]
  ignore_fields: [id, active]
# A webhook found on GitHub to the same host for the same events is left as it is unless a
# human chooses to set ours (which also sets a new secret).
conflict_options:
  - { key: keep_theirs, text: "Keep the webhook on GitHub as it is.", effect: none, default: true }
  - { key: set_ours, text: "Point it at the ADO subscription's receiver with a new secret.", effect: update_existing }
operations:
  level: 9
  tools:
    create: github.hooks.create
    update: github.hooks.create
    delete: github.hooks.delete
  # A webhook this run created is deleted by a rollback, before cutover only (ADR-078).
  compensation: delete
  references:
    - { path: repository, entity: code.repo }
# Each ADO service hook event and the GitHub webhook events that carry it. GitHub sends every
# action of an event (opened, closed, edited ...); a receiver that wanted only "created" must
# check the action field. Build and release events stay with Azure Pipelines (Track B).
event_map:
  git.push: [push]
  git.pullrequest.created: [pull_request]
  git.pullrequest.updated: [pull_request]
  git.pullrequest.merged: [pull_request]
  ms.vss-code.git-pullrequest-comment-event: [pull_request_review_comment, issue_comment]
  workitem.created: [issues]
  workitem.updated: [issues]
  workitem.deleted: [issues]
  workitem.restored: [issues]
  workitem.commented: [issue_comment]
---
# Webhooks (GitHub)

## What exists
Webhooks on the organization and on each repository, each with its events, whether it is
active, and its receiver. GitHub signs each delivery with the webhook's secret
(`X-Hub-Signature-256`).

## How to read
`github.hooks.list` with the organization reads the organization's webhooks and every
repository's. Each is listed with its receiver's host only: the URL's path and query can carry a
token.

## How to write
`github.hooks.create` makes the webhook for one ADO subscription: it reads the receiver URL from
ADO by subscription id, refuses one that is not https or resolves to a private address, stores
a new secret, and creates the webhook, inactive. Activating it is a cutover step, so receivers
do not get the same event from ADO and GitHub at once.

## Gotchas
- GitHub holds one webhook per receiver URL on a repository or the organization: subscriptions
  to the same receiver share one webhook, with the union of their events and one secret.
- GitHub webhooks cannot filter by branch or by other ADO filters; such a filter is noted in the
  plan, and the receiver gets every branch's events.
- A project-level subscription becomes a webhook on each of the project's migrated repositories.
- Work item events reach GitHub only once the project's boards move (Track C).
- The receiver owner must verify deliveries with the new secret, whose ref the webhook's state
  names; the value never leaves the secret store.

## Output contract
No records. The snapshot stores each webhook with its fingerprint.
