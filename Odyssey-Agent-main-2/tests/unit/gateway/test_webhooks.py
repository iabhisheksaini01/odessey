import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from ado_replay import SERVICE, AdoReplay, ado_client
from github_replay import github_client
from urmp_contracts.envelopes import ToolErrorCode, WouldAction, WouldResult
from urmp_contracts.tools.github import (
    OrgNameArgs,
    TargetWebhooks,
    WebhookRef,
    WebhookSpec,
    WebhookState,
)
from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline import outbound
from urmp_gateway.pipeline.creds import PURPOSE_TOOL_PREFIXES, CredentialPurpose
from urmp_gateway.registry import ToolContext, ToolRegistry
from urmp_gateway.toolboxes.github import GITHUB_TOOLS
from urmp_gateway.toolboxes.github.webhooks import webhook_body
from urmp_secrets.store import FileSecretStore

pytestmark = pytest.mark.unit

# GitHub webhooks for ADO web hook subscriptions (doc 10, 12.3 L9; ADR-076): the receiver URL is
# read from ADO inside the tool and checked; a new secret is stored first and reused by a retry;
# webhooks are made inactive; nothing outside the tool sees the URL's path or the secret.
ORG = "contoso-target"
HOOK = UUID("2f6ea4d1-0c52-4f3a-9d5e-8c1b7a3e6f20")
RECEIVER = "https://hooks.example.invalid/in/abc?token=s3cr3t-in-query"
REGISTRY = ToolRegistry.from_specs(GITHUB_TOOLS)


@dataclass
class Hub:
    repos: set[str] = field(default_factory=lambda: {"payments-api"})
    # place (repo name, or "" for the org) -> hook id -> hook
    hooks: dict[str, dict[int, dict[str, Any]]] = field(default_factory=dict)
    writes: list[tuple[str, str]] = field(default_factory=list)
    next_id: int = 100

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        body = json.loads(request.content) if request.content else None
        if method != "GET":
            self.writes.append((method, path))
        if path == f"/orgs/{ORG}/repos":
            return httpx.Response(200, json=[{"name": n} for n in sorted(self.repos)])
        if path.startswith(f"/orgs/{ORG}/hooks"):
            return self._hooks("", path.removeprefix(f"/orgs/{ORG}/hooks"), method, body)
        match = re.fullmatch(rf"/repos/{ORG}/([^/]+)(/.*)?", path)
        if match is None or match.group(1) not in self.repos:
            return httpx.Response(404, json={"message": "Not Found"})
        rest = match.group(2) or ""
        if rest == "":
            return httpx.Response(200, json={"name": match.group(1)})
        if rest == "/branches":
            return httpx.Response(200, json=[{"name": "main"}])
        if rest.startswith("/hooks"):
            return self._hooks(match.group(1), rest.removeprefix("/hooks"), method, body)
        return httpx.Response(404, json={"message": "Not Found"})

    def _hooks(self, place: str, rest: str, method: str, body: Any) -> httpx.Response:
        hooks = self.hooks.setdefault(place, {})
        if rest == "" and method == "GET":
            return httpx.Response(200, json=list(hooks.values()))
        if rest == "" and method == "POST":
            self.next_id += 1
            hooks[self.next_id] = {"id": self.next_id, **body}
            return httpx.Response(201, json=hooks[self.next_id])
        hook_id = int(rest.strip("/"))
        if method == "PATCH" and hook_id in hooks:
            hooks[hook_id] = {**hooks[hook_id], **body, "id": hook_id}
            return httpx.Response(200, json=hooks[hook_id])
        if method == "DELETE" and hook_id in hooks:
            del hooks[hook_id]
            return httpx.Response(204)
        return httpx.Response(404, json={"message": "Not Found"})


def ado(url: str = RECEIVER) -> AdoReplay:
    body = {"id": str(HOOK), "consumerInputs": {"url": url}}
    return AdoReplay({f"/_apis/hooks/subscriptions/{HOOK}": httpx.Response(200, json=body)})


@pytest.fixture(autouse=True)
def public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    async def resolve(host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(outbound, "resolve_host", resolve)


def ctx(hub: Hub, tool: str, store: FileSecretStore, source: AdoReplay) -> ToolContext:
    spec = REGISTRY.get(tool)
    assert spec is not None
    return ToolContext(caller=SERVICE, tool=tool, endpoint_class=spec.endpoint_class,
                       clients={"github": github_client(hub), "ado": ado_client(source)},
                       secrets=store)  # fmt: skip


def spec_args(repo: str | None = "payments-api", **changes: Any) -> WebhookSpec:
    base: dict[str, Any] = {"org": ORG, "repo": repo, "source_subscription": HOOK,
                            "events": ["push"], "active": False}  # fmt: skip
    return WebhookSpec.model_validate({**base, **changes})


async def create(hub: Hub, store: FileSecretStore, args: WebhookSpec,
                 source: AdoReplay | None = None) -> WebhookState:  # fmt: skip
    spec = REGISTRY.get("github.hooks.create")
    assert spec is not None
    found = await spec.fn(ctx(hub, spec.name, store, source or ado()), args)
    assert isinstance(found, WebhookState)
    return found


async def plan(hub: Hub, store: FileSecretStore, args: WebhookSpec) -> WouldResult:
    spec = REGISTRY.get("github.hooks.create")
    assert spec is not None
    assert spec.dry_run is not None
    planning = ctx(hub, spec.name, store, ado()).for_tool(spec.name, "github.rest.read")
    return await spec.dry_run(planning, args)


class TestCreate:
    async def test_a_webhook_goes_to_the_subscriptions_receiver_inactive(
        self, tmp_path: Path
    ) -> None:
        hub = Hub()
        found = await create(hub, FileSecretStore(tmp_path), spec_args())
        (hook,) = hub.hooks["payments-api"].values()
        assert hook["config"]["url"] == RECEIVER
        assert (hook["active"], hook["events"]) == (False, ["push"])
        assert (found.target_host, found.active, found.events) == (
            "hooks.example.invalid", False, ("push",),
        )  # fmt: skip

    async def test_the_new_secret_is_stored_and_named_never_returned(self, tmp_path: Path) -> None:
        hub, store = Hub(), FileSecretStore(tmp_path)
        found = await create(hub, store, spec_args())
        (hook,) = hub.hooks["payments-api"].values()
        path = found.secret.removeprefix("secret://file/") if found.secret else ""
        assert path.startswith(f"urmp/contoso-poc/webhook/{ORG}/payments-api/")
        stored = store.get(path)
        assert stored is not None
        assert hook["config"]["secret"] == stored.get_secret_value()
        assert len(stored.get_secret_value()) >= 40
        dumped = found.model_dump_json()
        assert stored.get_secret_value() not in dumped
        assert "s3cr3t" not in dumped
        assert "/in/abc" not in dumped

    async def test_a_retry_reuses_the_webhook_and_its_secret(self, tmp_path: Path) -> None:
        hub, store = Hub(), FileSecretStore(tmp_path)
        await create(hub, store, spec_args())
        first = next(iter(hub.hooks["payments-api"].values()))["config"]["secret"]
        await create(hub, store, spec_args())
        (hook,) = hub.hooks["payments-api"].values()
        assert hook["config"]["secret"] == first
        assert [m for m, _ in hub.writes] == ["POST", "PATCH"]

    async def test_an_org_level_subscription_becomes_an_org_webhook(self, tmp_path: Path) -> None:
        hub = Hub()
        found = await create(hub, FileSecretStore(tmp_path), spec_args(repo=None))
        assert list(hub.hooks[""]) == [found.id]
        assert found.repo is None

    async def test_a_private_receiver_is_refused_before_anything_is_written(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def private(host: str) -> list[str]:
            return ["169.254.169.254"]

        monkeypatch.setattr(outbound, "resolve_host", private)
        hub, store = Hub(), FileSecretStore(tmp_path)
        with pytest.raises(GatewayError) as caught:
            await create(hub, store, spec_args())
        assert caught.value.code is ToolErrorCode.PRECONDITION_FAILED
        assert hub.writes == []
        assert [p for p in tmp_path.rglob("*") if p.is_file()] == []

    # GitHub holds one webhook per receiver URL: a second subscription to it adds its events
    # and keeps the secret, so the receiver still verifies both.
    async def test_two_subscriptions_to_one_receiver_share_its_webhook(
        self, tmp_path: Path
    ) -> None:
        hub, store = Hub(), FileSecretStore(tmp_path)
        await create(hub, store, spec_args(events=["push"]))
        secret = next(iter(hub.hooks["payments-api"].values()))["config"]["secret"]
        other = UUID("7c1b2d3e-4f50-4a61-8b72-9c83d4e5f607")
        body = {"id": str(other), "consumerInputs": {"url": RECEIVER}}
        source = AdoReplay({f"/_apis/hooks/subscriptions/{other}": httpx.Response(200, json=body)})
        found = await create(hub, store, spec_args(source_subscription=other,
                                                   events=["pull_request"]), source)  # fmt: skip
        (hook,) = hub.hooks["payments-api"].values()
        assert sorted(hook["events"]) == ["pull_request", "push"]
        assert hook["config"]["secret"] == secret
        assert found.events == ("pull_request", "push")


# A rollback deletes the webhook the run created (ADR-078); a second delete does nothing.
class TestDelete:
    async def test_a_delete_removes_the_webhook_once(self, tmp_path: Path) -> None:
        hub, store = Hub(), FileSecretStore(tmp_path)
        await create(hub, store, spec_args())
        spec = REGISTRY.get("github.hooks.delete")
        assert spec is not None
        assert spec.dry_run is not None
        ref = WebhookRef(org=ORG, repo="payments-api", source_subscription=HOOK)
        planning = ctx(hub, spec.name, store, ado()).for_tool(spec.name, "github.rest.read")
        assert (await spec.dry_run(planning, ref)).would is WouldAction.DELETE
        found = await spec.fn(ctx(hub, spec.name, store, ado()), ref)
        assert isinstance(found, WebhookState)
        assert found.id is None
        assert hub.hooks["payments-api"] == {}
        assert (await spec.dry_run(planning, ref)).would is WouldAction.NOOP


class TestApprovedBody:
    def test_the_approved_body_holds_refs_not_the_url_or_secret(self) -> None:
        body = webhook_body(spec_args(events=["push", "pull_request"]))
        config = {"url": f"ref://ado-hook/{HOOK}", "content_type": "json", "insecure_ssl": "0",
                  "secret": "ref://secret/webhook"}  # fmt: skip
        assert body["config"] == config
        assert (body["active"], body["events"]) == (False, ["pull_request", "push"])


class TestPlan:
    async def test_a_webhook_on_a_repository_not_yet_imported_waits(self, tmp_path: Path) -> None:
        result = await plan(Hub(repos=set()), FileSecretStore(tmp_path), spec_args())
        assert result.would is WouldAction.CREATE
        assert [p.check for p in result.preconditions] == ["repository exists"]

    async def test_a_missing_webhook_is_a_create(self, tmp_path: Path) -> None:
        result = await plan(Hub(), FileSecretStore(tmp_path), spec_args())
        assert (result.would, result.preconditions) == (WouldAction.CREATE, [])

    async def test_the_same_webhook_with_its_secret_is_a_noop(self, tmp_path: Path) -> None:
        hub, store = Hub(), FileSecretStore(tmp_path)
        await create(hub, store, spec_args())
        assert (await plan(hub, store, spec_args())).would is WouldAction.NOOP

    async def test_other_events_are_an_update(self, tmp_path: Path) -> None:
        hub, store = Hub(), FileSecretStore(tmp_path)
        await create(hub, store, spec_args())
        result = await plan(hub, store, spec_args(events=["push", "issues"]))
        assert result.would is WouldAction.UPDATE
        assert [c.path for c in result.diff or []] == ["events"]


class TestRead:
    async def test_the_listing_names_hosts_never_urls(self, tmp_path: Path) -> None:
        hub = Hub()
        await create(hub, FileSecretStore(tmp_path), spec_args())
        spec = REGISTRY.get("github.hooks.list")
        assert spec is not None
        found = await spec.fn(ctx(hub, spec.name, FileSecretStore(tmp_path), ado()),
                              OrgNameArgs(org=ORG))  # fmt: skip
        assert isinstance(found, TargetWebhooks)
        (hook,) = found.items
        assert (hook.repository, hook.target_host, hook.active) == (
            "payments-api", "hooks.example.invalid", False,
        )  # fmt: skip
        assert "s3cr3t" not in found.model_dump_json()

    async def test_the_read_back_of_a_missing_webhook_is_not_found(self, tmp_path: Path) -> None:
        spec = REGISTRY.get("github.hooks.get")
        assert spec is not None
        args = WebhookRef(org=ORG, repo="payments-api", source_subscription=HOOK)
        with pytest.raises(GatewayError) as caught:
            await spec.fn(ctx(Hub(), spec.name, FileSecretStore(tmp_path), ado()), args)
        assert caught.value.code is ToolErrorCode.NOT_FOUND

    def test_an_empty_repo_in_a_natural_key_means_the_org(self) -> None:
        assert WebhookRef(org=ORG, repo="", source_subscription=HOOK).repo is None


# The ADO token reaches exactly the tools that read a subscription's receiver URL.
def test_only_the_webhook_tools_that_find_the_receiver_may_hold_the_ado_token() -> None:
    github = [p for p in PURPOSE_TOOL_PREFIXES[CredentialPurpose.ADO_API] if p.startswith("github")]
    assert github == [
        "github.hooks.create", "github.hooks.get", "github.hooks.find", "github.hooks.delete",
    ]  # fmt: skip
    assert not any(t.name.startswith(tuple(github)) and t.name not in github
                   for t in GITHUB_TOOLS)  # fmt: skip
