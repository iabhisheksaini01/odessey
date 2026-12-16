from urllib.parse import urlsplit
from uuid import UUID

from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role
from urmp_contracts.tools.ado import HookSubscription, HookSubscriptions, OrgArgs

from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.ado.base import API_7_1, get_object, list_values, segment
from urmp_gateway.toolboxes.ado.core import org_scope
from urmp_gateway.toolboxes.records import json_object, provider_record, unreadable

SUBSCRIPTIONS = "/_apis/hooks/subscriptions"
# Filters read as their own fields. tfsSubscriptionId is ADO's internal link to the event
# subscription behind the hook, not a filter.
NAMED_FILTERS = frozenset({"projectId", "repository", "branch", "tfsSubscriptionId"})


def _text(value: JsonValue) -> str | None:
    return value if isinstance(value, str) and value else None


def _set(inputs: dict[str, JsonValue]) -> list[str]:
    return sorted(name for name, value in inputs.items() if value not in (None, ""))


def _names_of(names: list[str]) -> list[JsonValue]:
    return list(names)


def _subscription(
    raw: dict[str, JsonValue], names: dict[str, str | None], what: str
) -> HookSubscription:
    publisher = json_object(raw.get("publisherInputs") or {}, what)
    consumer = json_object(raw.get("consumerInputs") or {}, what)
    url = _text(consumer.get("url"))
    parts = urlsplit(url) if url else None
    project = _text(publisher.get("projectId"))
    repository = _text(publisher.get("repository"))
    return provider_record(
        HookSubscription,
        {
            "id": raw.get("id"),
            "publisher_id": raw.get("publisherId"),
            "event_type": raw.get("eventType"),
            "consumer_id": raw.get("consumerId"),
            "consumer_action_id": raw.get("consumerActionId"),
            "status": raw.get("status"),
            "project_id": project,
            "project_name": names.get(project) if project else None,
            "repository_id": repository,
            "repository_name": names.get(repository) if repository else None,
            "branch": _text(publisher.get("branch")),
            "other_filters": _names_of([n for n in _set(publisher) if n not in NAMED_FILTERS]),
            "consumer_inputs": _names_of(_set(consumer)),
            "target_scheme": parts.scheme if parts else None,
            "target_host": parts.hostname if parts else None,
        },
        what,
    )


def _filter_ids(raw: list[dict[str, JsonValue]], name: str) -> set[str]:
    found = set()
    for item in raw:
        value = json_object(item.get("publisherInputs") or {}, SUBSCRIPTIONS).get(name)
        if isinstance(value, str) and value:
            found.add(value)
    return found


# The names the filters point at: projects from one listing, each filtered repository by id
# (rare; a repository deleted since answers 404 and has no name).
async def _names(ctx: ToolContext, raw: list[dict[str, JsonValue]]) -> dict[str, str | None]:
    names: dict[str, str | None] = {}
    if _filter_ids(raw, "projectId"):
        for project in await list_values(ctx, "/_apis/projects", API_7_1):
            names[str(project.get("id"))] = _text(project.get("name"))
    for repo_id in sorted(_filter_ids(raw, "repository")):
        path = f"/_apis/git/repositories/{segment(repo_id)}"
        found = await ctx.ado.request("GET", path, params=API_7_1, read_statuses=(404,))
        names[repo_id] = (
            _text(json_object(found.json(), path).get("name")) if found.status == 200 else None
        )
    return names


# Every service hook subscription of the organization, in one response (the API does not page).
async def list_subscriptions_fn(ctx: ToolContext, args: OrgArgs) -> HookSubscriptions:
    raw = await list_values(ctx, SUBSCRIPTIONS, API_7_1)
    names = await _names(ctx, raw)
    return HookSubscriptions(items=tuple(_subscription(item, names, SUBSCRIPTIONS) for item in raw))


# The whole consumer URL of one subscription, for the GitHub webhook that replaces it. Read at
# call time inside the gateway, so it is never stored, planned or logged.
async def subscription_url(ctx: ToolContext, subscription_id: UUID) -> str:
    path = f"{SUBSCRIPTIONS}/{segment(str(subscription_id))}"
    consumer = json_object((await get_object(ctx, path, API_7_1)).get("consumerInputs"), path)
    url = _text(consumer.get("url"))
    if url is None:
        raise unreadable(path, "the subscription has no consumer url")
    return url


list_subscriptions = tool(
    name="ado.hooks.list_subscriptions",
    description=(
        "Lists the organization's service hook subscriptions: event, consumer and action, status,"
        " project, repository and branch filters, and the receiver's host (never its full URL)."
    ),
    domain=Domain.INTEGRATIONS,
    role=Role.READ,
    input_model=OrgArgs,
    output_model=HookSubscriptions,
    endpoint_class="ado.rest.read",
    scope=org_scope,
)(list_subscriptions_fn)
