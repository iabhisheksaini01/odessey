from collections.abc import Mapping
from uuid import UUID

import pytest
from urmp_contracts.envelopes import Role
from urmp_contracts.errors import GatewayRefusedError
from urmp_contracts.tools.ado import OrgRegion
from urmp_contracts.tools.github import GitHubMeta, Organization
from urmp_control.extraction import ToolRefusedError
from urmp_control.gateway_client import GatewayToolFailedError
from urmp_control.llm.types import JsonObject
from urmp_control.providers import (
    RESOLVER,
    SCOPE_CHECK,
    SOURCE_REGION,
    TARGET_META,
    TARGET_ORG,
    probe_providers,
    resolver_caller,
)

pytestmark = pytest.mark.unit

TENANT_ID = "c388e54f-8659-592f-91b9-38b7ec96ed0e"
REPLIES: dict[str, JsonObject] = {
    SOURCE_REGION: {
        "status": "ok",
        "data": {"deployment_type": "hosted", "scale_unit": "tfsprodcin2", "tenant_id": TENANT_ID},
    },
    TARGET_META: {"status": "ok", "data": {"installed_version": None}},
    TARGET_ORG: {
        "status": "ok",
        "data": {"id": 1000001, "login": "contoso-target", "plan": "enterprise"},
    },
    SCOPE_CHECK: {
        "status": "ok",
        "data": {
            "areas": [
                {
                    "area": "graph",
                    "scope": "Graph (Read)",
                    "tools": ["ado.graph.list_users"],
                    "status": 401,
                    "granted": False,
                }
            ]
        },
    },
}


class Tools:
    def __init__(self, replies: Mapping[str, JsonObject]) -> None:
        self.replies = replies
        self.calls: list[tuple[str, JsonObject]] = []

    async def call(self, name: str, arguments: JsonObject) -> JsonObject:
        self.calls.append((name, arguments))
        return self.replies[name]


def error(code: str, retryable: bool) -> JsonObject:
    return {"status": "error", "error": {"code": code, "message": "no", "retryable": retryable}}


async def test_probes_the_source_region_and_the_target_org() -> None:
    tools = Tools(REPLIES)
    probes = await probe_providers(tools, "contoso-target")
    assert probes.region == OrgRegion(
        deployment_type="hosted", scale_unit="tfsprodcin2", tenant_id=UUID(TENANT_ID)
    )
    assert probes.meta == GitHubMeta(installed_version=None)
    assert probes.org == Organization(id=1000001, login="contoso-target", plan="enterprise")
    assert probes.scopes is not None
    assert [(a.area, a.granted) for a in probes.scopes.areas] == [("graph", False)]
    assert tools.calls == [
        (SOURCE_REGION, {}),
        (TARGET_META, {}),
        (TARGET_ORG, {"org": "contoso-target"}),
        (SCOPE_CHECK, {}),
    ]


async def test_a_refused_probe_keeps_the_gateway_error() -> None:
    tools = Tools({**REPLIES, TARGET_ORG: error("SCOPE_DENIED", retryable=False)})
    with pytest.raises(ToolRefusedError) as caught:
        await probe_providers(tools, "contoso-target")
    assert caught.value.tool_error.code == "SCOPE_DENIED"


async def test_a_retryable_probe_error_is_raised_for_the_activity_retry() -> None:
    tools = Tools({**REPLIES, SOURCE_REGION: error("PROVIDER_5XX", retryable=True)})
    with pytest.raises(GatewayToolFailedError):
        await probe_providers(tools, "contoso-target")


async def test_a_probe_without_inline_data_is_refused() -> None:
    tools = Tools({**REPLIES, TARGET_META: {"status": "ok", "data": None}})
    with pytest.raises(GatewayRefusedError, match=TARGET_META):
        await probe_providers(tools, "contoso-target")


async def test_a_probe_answer_that_breaks_its_contract_is_refused() -> None:
    tools = Tools({**REPLIES, TARGET_ORG: {"status": "ok", "data": {"id": "x"}}})
    with pytest.raises(GatewayRefusedError, match=TARGET_ORG):
        await probe_providers(tools, "contoso-target")


def test_the_resolver_reads_as_a_service_without_a_skill() -> None:
    caller = resolver_caller("contoso-poc", "run_0007")
    assert (caller.principal, caller.role, caller.skill) == (RESOLVER, Role.READ, None)
    assert (caller.tenant, caller.run_id) == ("contoso-poc", "run_0007")
