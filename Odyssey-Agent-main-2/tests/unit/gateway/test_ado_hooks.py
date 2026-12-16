from typing import Any
from uuid import UUID

import httpx
import pytest
from ado_replay import AdoReplay, ado_client, call, spec
from gateway_fakes import caller
from urmp_contracts.envelopes import ToolErrorCode
from urmp_contracts.tools.ado import HookSubscriptions
from urmp_gateway.errors import GatewayError
from urmp_gateway.registry import ToolContext
from urmp_gateway.toolboxes.ado.hooks import subscription_url

pytestmark = pytest.mark.unit

# Service hook subscriptions (doc 10, 12.3 L9; ADR-076), shaped as the live org answers: the
# receiver URL's path and query can carry a token, so only scheme and host leave the tool.
HOOK_ID = "2f6ea4d1-0c52-4f3a-9d5e-8c1b7a3e6f20"
PROJECT_ID = "6ce954b1-ce1f-45d1-b94d-e6bf2464ba2c"
RECEIVER_URL = "https://hooks.example.invalid/receive/abc123?token=s3cr3t"


def subscription(**changes: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": HOOK_ID, "url": "https://dev.azure.com/x", "status": "enabled",
        "publisherId": "tfs", "eventType": "git.push", "subscriber": None,
        "resourceVersion": "1.0", "eventDescription": "Any repository",
        "consumerId": "webHooks", "consumerActionId": "httpRequest",
        "actionDescription": "To host hooks.example.invalid",
        "createdBy": {"displayName": "Someone", "uniqueName": "someone@example.invalid"},
        "modifiedBy": {"displayName": "Someone", "uniqueName": "someone@example.invalid"},
        "publisherInputs": {"projectId": PROJECT_ID, "tfsSubscriptionId": "x"},
        "consumerInputs": {"url": RECEIVER_URL},
    }  # fmt: skip
    return {**base, **changes}


PROJECTS = {"count": 1, "value": [{"id": PROJECT_ID, "name": "Payments"}]}


def listing(*items: dict[str, Any], repos: dict[str, httpx.Response] | None = None) -> AdoReplay:
    body = {"count": len(items), "value": list(items)}
    return AdoReplay(
        {
            "/_apis/hooks/subscriptions": httpx.Response(200, json=body),
            "/_apis/projects": httpx.Response(200, json=PROJECTS),
            **(repos or {}),
        }
    )


async def subscriptions(
    *items: dict[str, Any], repos: dict[str, httpx.Response] | None = None
) -> HookSubscriptions:
    result = await call(listing(*items, repos=repos), "ado.hooks.list_subscriptions")
    assert isinstance(result, HookSubscriptions)
    return result


async def test_a_web_hook_is_read_with_its_filters_and_receiver_host() -> None:
    (hook,) = (await subscriptions(subscription())).items
    assert (hook.event_type, hook.consumer_id, hook.consumer_action_id) == (
        "git.push", "webHooks", "httpRequest",
    )  # fmt: skip
    assert (hook.project_id, hook.repository_id, hook.branch) == (UUID(PROJECT_ID), None, None)
    assert hook.project_name == "Payments"
    assert (hook.target_scheme, hook.target_host) == ("https", "hooks.example.invalid")
    assert hook.consumer_inputs == ("url",)


async def test_the_receiver_url_path_query_and_people_never_leave_the_tool() -> None:
    dumped = (await subscriptions(subscription())).model_dump_json()
    assert "s3cr3t" not in dumped
    assert "/receive/" not in dumped
    assert "someone" not in dumped.lower()


async def test_repository_and_branch_filters_are_kept_other_filters_by_name() -> None:
    inputs = {"projectId": PROJECT_ID, "tfsSubscriptionId": "x", "repository": "repo-1",
              "branch": "main", "pushedBy": "a group", "areaPath": ""}  # fmt: skip
    repo = {"/_apis/git/repositories/repo-1": httpx.Response(200, json={"name": "payments-api"})}
    (hook,) = (await subscriptions(subscription(publisherInputs=inputs), repos=repo)).items
    assert (hook.repository_id, hook.repository_name, hook.branch) == (
        "repo-1", "payments-api", "main",
    )  # fmt: skip
    assert hook.other_filters == ("pushedBy",)
    assert "a group" not in hook.model_dump_json()


async def test_a_filter_on_a_deleted_repository_has_no_name() -> None:
    inputs = {"projectId": PROJECT_ID, "repository": "gone"}
    repo = {"/_apis/git/repositories/gone": httpx.Response(404, json={"message": "no"})}
    (hook,) = (await subscriptions(subscription(publisherInputs=inputs), repos=repo)).items
    assert (hook.repository_id, hook.repository_name) == ("gone", None)


async def test_an_empty_filter_means_any() -> None:
    inputs = {"projectId": "", "repository": "", "tfsSubscriptionId": "x"}
    (hook,) = (await subscriptions(subscription(publisherInputs=inputs))).items
    assert (hook.project_id, hook.repository_id) == (None, None)


async def test_the_full_url_is_read_by_id_for_the_webhook_only() -> None:
    replay = AdoReplay({f"/_apis/hooks/subscriptions/{HOOK_ID}":
                        httpx.Response(200, json=subscription())})  # fmt: skip
    target = spec("ado.hooks.list_subscriptions")
    ctx = ToolContext(caller=caller(), tool=target.name, endpoint_class=target.endpoint_class,
                      clients={"ado": ado_client(replay)})  # fmt: skip
    assert await subscription_url(ctx, UUID(HOOK_ID)) == RECEIVER_URL


async def test_a_subscription_without_a_url_is_unreadable() -> None:
    body = subscription(consumerInputs={})
    replay = AdoReplay({f"/_apis/hooks/subscriptions/{HOOK_ID}": httpx.Response(200, json=body)})
    target = spec("ado.hooks.list_subscriptions")
    ctx = ToolContext(caller=caller(), tool=target.name, endpoint_class=target.endpoint_class,
                      clients={"ado": ado_client(replay)})  # fmt: skip
    with pytest.raises(GatewayError) as caught:
        await subscription_url(ctx, UUID(HOOK_ID))
    assert caught.value.code is ToolErrorCode.UNREADABLE
