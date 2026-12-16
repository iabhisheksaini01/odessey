# ADR-076: Webhooks at L9, with new secrets the platform stores

## Status
Accepted

## Context
Doc 10, 12.3 L9: each ADO service hook becomes a GitHub webhook; ADO never returns a hook's
secret, so each gets a new one, stored, and named to the receiver's owner. The seeded org has
six web hook subscriptions, two per project (git.push, git.pullrequest.created,
workitem.created), each filtered to its project.

Three things shaped the design:
- A receiver URL's path and query can carry a token. The canonical model keeps only the host
  (ADR-049), and nothing that leaves the gateway may hold the URL.
- GitHub webhooks are per repository or per organization, and GitHub holds one webhook per
  receiver URL in a place. ADO's are org-wide subscriptions with project, repository and branch
  filters.
- A webhook made active starts delivering at once (GitHub sends a ping on creation), while ADO's
  hook still fires: receivers would get each event twice before cutover.

## Decision
- **Source skill** `azure-devops/integrations.service-hook` with tool
  `ado.hooks.list_subscriptions`: event, consumer, action, status, project and repository by
  name, branch, the names of other filters and of the consumer inputs set, and the receiver's
  scheme and host. Never the URL's path or query, a consumer input's value, or who made or changed
  the subscription. Canonical `service_hook` 1.1.0 adds `repository`, `branch` and
  `other_filters`. Only web hooks (`webHooks` / `httpRequest`) have a rule; any other consumer
  goes to the mapping queue. A new scope area `hooks` (Service Hooks (Read)) joins the token
  check (ADR-075). The ADO recorder keeps a consumer input's URL as scheme and host only and
  redacts every other input.
- **Target skill** `github/integrations.webhook`, level 9, with tools `github.hooks.list`,
  `github.hooks.get` (read-back) and `github.hooks.create`. Its front matter `event_map` (a new
  target-skill field) holds each ADO event's GitHub events, as data. A project's subscription
  becomes a webhook on each of the project's planned repositories, a repository's on that one,
  one with no project on the organization; an event with no GitHub event, a filter on a repository
  the plan does not hold, a branch filter and any other filter are plan notes.
- **Every webhook is created inactive** (user's choice). Activation is a cutover step or a
  human's choice per webhook; work item events also wait for the project's boards (Track C).
- **The URL stays in the gateway.** The plan and the approved body carry
  `ref://ado-hook/<subscription id>`; `github.hooks.create` and its read-back read the URL from
  ADO by id at call time. The ADO token is granted to exactly those two tools, by full name.
  Before GitHub is asked to call a receiver, `pipeline/outbound.check_receiver` requires https and
  that every address the host resolves to is global (no loopback, private, link-local or
  reserved). Its messages name the host only.
- **One webhook per receiver URL.** A second subscription to the same receiver adds its events to
  the existing webhook; the read-back checks the subscription's events are included.
- **Secrets.** A new 32-byte secret is stored before the webhook is made, under
  `urmp/<tenant>/webhook/<org>/<repo or _org>/<digest of the receiver URL>`, so a retry and a
  second subscription to the same receiver reuse it. `urmp_secrets.store`: `SecretStore` (ref,
  get, put), `AwsSecretsManagerStore` (create, or put a new value when it exists) for
  deployments, `FileSecretStore` (one 0600 file per secret under a root, paths kept inside it)
  for development. Profile `gateway.secret_store` (settings 6.12.0); none configured means a
  tool that makes a secret cannot run. The webhook's state names the secret's ref, never its
  value; gateway redaction keeps `secret://` refs (only the value after a `secret:` key is a
  secret).

## Consequences
- The GitHub App needs the repository permission Webhooks (read and write) and the organization
  permission Webhooks. Without the repository one, `github.hooks.list` is refused (403) and the
  target snapshot of a run with service hooks fails. The webhook skill's fixtures are recorded
  once the App has it.
- Reconcile keys a webhook by repository, receiver host and events: two receivers on one host for
  the same events in one place compare as one.
- GitHub sends every action of an event (`pull_request` opened, closed, edited ...); a receiver
  that wanted only "created" must check the action.
- No deployment has a real AWS account yet: the AWS store is tested with botocore's Stubber; the
  live run uses the file store.
- The receiver's owner is told where the secret is through the webhook's state; a checklist item
  that hands it over is for Phase 14 (cutover), with activation.
