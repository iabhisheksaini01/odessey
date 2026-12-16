import hashlib
import secrets
from urllib.parse import urlsplit

from pydantic import JsonValue, SecretStr
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import FieldChange, Role, ToolErrorCode, WouldAction, WouldResult
from urmp_contracts.tools.github import (
    OrgNameArgs,
    RepoRef,
    TargetWebhook,
    TargetWebhooks,
    WebhookRef,
    WebhookSpec,
    WebhookState,
)

from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.outbound import check_receiver
from urmp_gateway.pipeline.scope import Scope
from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.ado.hooks import subscription_url
from urmp_gateway.toolboxes.github.listing import listed, org_path, repo_path
from urmp_gateway.toolboxes.github.repo_writes import get_repo_fn
from urmp_gateway.toolboxes.github.repos import org_repos
from urmp_gateway.toolboxes.github.writes import pending, plan_create, plan_delete, plan_update
from urmp_gateway.toolboxes.records import json_object

# GitHub webhooks that replace ADO web hook subscriptions (doc 10, 12.3 L9; ADR-076). The
# receiver URL is read from ADO by subscription id inside this tool and never leaves it: the
# plan and the approved body carry ref://ado-hook/<id>, and the read-back names its host only.
# Each webhook gets a new secret, stored before the webhook is made under a path fixed by the
# webhook, so a retry reuses it; the state names the secret's ref, never its value.
CREATE = "github.hooks.create"
DELETE = "github.hooks.delete"
SECRET_BYTES = 32


def _org_scope(args: OrgNameArgs) -> Scope:
    return Scope(provider="github", org=args.org)


def webhook_scope(args: WebhookRef) -> Scope:
    return Scope(provider="github", org=args.org)


def webhook_key(args: WebhookRef) -> tuple[str, ...]:
    return (args.org, args.repo or "", str(args.source_subscription))


def _hooks(org: str, repo: str | None, *parts: str) -> str:
    return repo_path(org, repo, "hooks", *parts) if repo else org_path(org, "hooks", *parts)


def _host(item: dict[str, JsonValue], what: str) -> str | None:
    url = json_object(item.get("config") or {}, what).get("url")
    return urlsplit(url).hostname if isinstance(url, str) else None


def _events(item: dict[str, JsonValue]) -> tuple[str, ...]:
    found = item.get("events")
    return tuple(sorted(e for e in found if isinstance(e, str))) if isinstance(found, list) else ()


def _target(item: dict[str, JsonValue], repo: str | None, what: str) -> TargetWebhook | None:
    hook_id = item.get("id")
    if not isinstance(hook_id, int):
        return None
    active, host = item.get("active") is True, _host(item, what)
    return TargetWebhook(repository=repo, id=hook_id, events=_events(item), active=active,
                         target_host=host)  # fmt: skip


async def list_webhooks_fn(ctx: ToolContext, args: OrgNameArgs) -> TargetWebhooks:
    found: list[TargetWebhook] = []
    places: list[str | None] = [None]
    for listed_repo in await org_repos(ctx, args.org):
        name = listed_repo.get("name")
        if isinstance(name, str):
            places.append(name)
    for place in places:
        path = _hooks(args.org, place)
        for item in await listed(ctx, path):
            hook = _target(item, place, path)
            if hook is not None:
                found.append(hook)
    return TargetWebhooks(items=tuple(found))


# GitHub holds one webhook per receiver URL on a repository or the organization, so
# subscriptions that share a receiver share its webhook and its secret: the path is keyed by
# the URL's digest, never the URL.
def secret_path(ctx: ToolContext, args: WebhookRef, url: str) -> str:
    place = args.repo or "_org"
    digest = hashlib.sha256(url.encode()).hexdigest()[:24]
    return f"urmp/{ctx.caller.tenant}/webhook/{args.org}/{place}/{digest}"


# The receiver's whole URL, read from ADO now and checked before GitHub is asked to call it.
async def _receiver(ctx: ToolContext, args: WebhookRef) -> str:
    url = await subscription_url(ctx.for_tool(ctx.tool, "ado.rest.read"), args.source_subscription)
    await check_receiver(url)
    return url


async def _existing(ctx: ToolContext, args: WebhookRef, url: str) -> dict[str, JsonValue] | None:
    path = _hooks(args.org, args.repo)
    for item in await listed(ctx, path):
        if json_object(item.get("config") or {}, path).get("url") == url:
            return item
    return None


async def _state(ctx: ToolContext, args: WebhookRef, url: str) -> WebhookState:
    found = await _existing(ctx, args, url)
    if found is None:
        return WebhookState(
            org=args.org, repo=args.repo, source_subscription=args.source_subscription
        )
    path = secret_path(ctx, args, url)
    stored = ctx.secret_store.get(path) is not None
    hook_id = found.get("id")
    return WebhookState(
        org=args.org, repo=args.repo, source_subscription=args.source_subscription,
        id=hook_id if isinstance(hook_id, int) else None, events=_events(found),
        active=found.get("active") is True, target_host=urlsplit(url).hostname,
        secret=str(ctx.secret_store.ref(path)) if stored else None,
    )  # fmt: skip


# What the manifest approves: the receiver and the secret as refs the tool resolves itself.
def webhook_body(args: WebhookSpec) -> dict[str, JsonValue]:
    return _body(args, f"ref://ado-hook/{args.source_subscription}", "ref://secret/webhook")


def _body(args: WebhookSpec, url: str, secret: str) -> dict[str, JsonValue]:
    return {
        "name": "web", "active": args.active, "events": list(args.events),
        "config": {"url": url, "content_type": "json", "insecure_ssl": "0", "secret": secret},
    }  # fmt: skip


async def get_webhook_fn(ctx: ToolContext, args: WebhookRef) -> WebhookState:
    found = await _state(ctx, args, await _receiver(ctx, args))
    if found.id is None:
        raise GatewayError(ToolErrorCode.NOT_FOUND, "no webhook to the subscription's receiver")
    return found


async def plan_webhook(ctx: ToolContext, args: WebhookSpec) -> WouldResult:
    body = webhook_body(args)
    path = _hooks(args.org, args.repo)
    if args.repo and not (await get_repo_fn(ctx, RepoRef(org=args.org, repo=args.repo))).exists:
        waits = [pending("repository exists", f"{args.repo} is imported earlier in the plan")]
        return plan_create(CREATE, "POST", path, body, waits)
    current = await _state(ctx, args, await _receiver(ctx, args))
    if current.id is None:
        return plan_create(CREATE, "POST", path, body, [])
    found = current.model_dump(mode="json")
    events = _merged(current.events, args.events)
    diff = [
        FieldChange(path=name, current=list(old) if isinstance(old, tuple) else old,
                    proposed=list(new) if isinstance(new, tuple) else new)
        for name, old, new in (("events", current.events, events),
                               ("active", current.active, args.active))
        if old != new
    ]  # fmt: skip
    if not diff and current.secret is not None:
        return WouldResult(tool=CREATE, would=WouldAction.NOOP, current=found)
    return plan_update(CREATE, "PATCH", _hooks(args.org, args.repo, str(current.id)), body,
                       found, diff or [FieldChange(path="config.secret", current=None,
                                                   proposed="stored")])  # fmt: skip


# A webhook another subscription to the same receiver made keeps its events too.
def _merged(current: tuple[str, ...], wanted: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(sorted({*current, *wanted}))


async def create_webhook_fn(ctx: ToolContext, args: WebhookSpec) -> WebhookState:
    url = await _receiver(ctx, args)
    store, path = ctx.secret_store, secret_path(ctx, args, url)
    secret = store.get(path)
    if secret is None:
        secret = SecretStr(secrets.token_urlsafe(SECRET_BYTES))
        store.put(path, secret)
    existing = await _existing(ctx, args, url)
    events = _merged(_events(existing) if existing else (), args.events)
    body = _body(args.model_copy(update={"events": events}), url, secret.get_secret_value())
    if existing is None:
        await ctx.github.post(_hooks(args.org, args.repo), json=body)
    else:
        await ctx.github.patch(_hooks(args.org, args.repo, str(existing.get("id"))), json=body)
    found = await _state(ctx, args, url)
    landed = found.id is not None and set(args.events) <= set(found.events)
    if not landed or found.active != args.active:
        raise GatewayError(ToolErrorCode.PROVIDER_5XX, "the webhook differs after the write")
    return found


list_webhooks = tool(
    name="github.hooks.list",
    description="Lists the organization's webhooks and every repository's, each with its "
    "events, whether it is active and its receiver's host.",
    domain=Domain.INTEGRATIONS, role=Role.READ, input_model=OrgNameArgs,
    output_model=TargetWebhooks, endpoint_class="github.rest.read", scope=_org_scope,
)(list_webhooks_fn)  # fmt: skip

get_webhook = tool(
    name="github.hooks.get",
    description="Gets the webhook that replaces an ADO service hook subscription: its events, "
    "whether it is active, its receiver's host and where its secret is stored.",
    domain=Domain.INTEGRATIONS, role=Role.READ, input_model=WebhookRef,
    output_model=WebhookState, endpoint_class="github.rest.read", scope=webhook_scope,
)(get_webhook_fn)  # fmt: skip

create_webhook = tool(
    name=CREATE,
    description="Creates the GitHub webhook that replaces an ADO web hook subscription, to the "
    "same receiver with a new secret the platform stores; an existing one is updated.",
    domain=Domain.INTEGRATIONS, role=Role.EXECUTE, input_model=WebhookSpec,
    output_model=WebhookState, endpoint_class="github.rest.write", scope=webhook_scope,
    natural_key=webhook_key, read_back="github.hooks.get", dry_run=plan_webhook,
    request_body=webhook_body,
)(create_webhook_fn)  # fmt: skip


# A rollback deletes a webhook this run created (ADR-078); its stored secret is kept, as the
# audit names it.
async def find_webhook_fn(ctx: ToolContext, args: WebhookRef) -> WebhookState:
    return await _state(ctx, args, await _receiver(ctx, args))


async def plan_delete_webhook(ctx: ToolContext, args: WebhookRef) -> WouldResult:
    found = await find_webhook_fn(ctx, args)
    if found.id is None:
        return plan_delete(DELETE, _hooks(args.org, args.repo), None)
    return plan_delete(DELETE, _hooks(args.org, args.repo, str(found.id)), {"id": found.id})


async def delete_webhook_fn(ctx: ToolContext, args: WebhookRef) -> WebhookState:
    found = await find_webhook_fn(ctx, args)
    if found.id is not None:
        await ctx.github.delete(_hooks(args.org, args.repo, str(found.id)))
    return await find_webhook_fn(ctx, args)


find_webhook = tool(
    name="github.hooks.find",
    description="Finds the webhook that replaces an ADO service hook subscription; no id when "
    "there is none.",
    domain=Domain.INTEGRATIONS, role=Role.READ, input_model=WebhookRef,
    output_model=WebhookState, endpoint_class="github.rest.read", scope=webhook_scope,
)(find_webhook_fn)  # fmt: skip

delete_webhook = tool(
    name=DELETE,
    description="Deletes a webhook the run created, when a rollback undoes it.",
    domain=Domain.INTEGRATIONS, role=Role.EXECUTE, input_model=WebhookRef,
    output_model=WebhookState, endpoint_class="github.rest.write", scope=webhook_scope,
    natural_key=webhook_key, read_back="github.hooks.find", dry_run=plan_delete_webhook,
)(delete_webhook_fn)  # fmt: skip

WEBHOOK_TOOLS = (list_webhooks, get_webhook, create_webhook, find_webhook, delete_webhook)
