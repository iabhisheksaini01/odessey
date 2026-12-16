import json
from collections.abc import Mapping
from typing import Any

import pytest
from ado_replay import AdoReplay, Route, ado_client, fixture, spec
from gateway_fakes import SKILL, caller, gateway, token, worker
from jsonschema import Draft202012Validator
from mcp.shared.exceptions import MCPError
from mcp_helpers import connected, http
from mcp_types import CallToolResult, Tool
from mcp_types.jsonrpc import INTERNAL_ERROR, INVALID_REQUEST
from urmp_contracts.envelopes import Role, tool_allowlist_hash
from urmp_gateway.pipeline.authz import SkillGrants
from urmp_gateway.pipeline.handler import Gateway
from urmp_gateway.pipeline.ledger import InMemoryLedger
from urmp_gateway.toolboxes.ado import ADO_TOOLS

pytestmark = pytest.mark.unit

SERVICE = caller(principal="service:discovery", skill=None, tool_allowlist_hash=None)
MODES = ["legacy", "2026-07-28"]


def recorded(*names: str) -> dict[str, Route]:
    return {fixture(name)["request"]["path"]: name for name in names}


def ado_gateway(
    routes: dict[str, Route] | None = None,
    *,
    ledger: InMemoryLedger | None = None,
    skill_tools: Mapping[str, SkillGrants] | None = None,
) -> Gateway:
    return gateway(
        specs=ADO_TOOLS,
        clients={"ado": ado_client(AdoReplay(routes or {}))},
        ledger=ledger,
        skill_tools=skill_tools or {},
    )


def by_name(tools: list[Tool]) -> dict[str, Tool]:
    return {t.name: t for t in tools}


@pytest.mark.parametrize("mode", MODES)
async def test_lists_every_tool_with_schemas_and_hints(mode: str) -> None:
    async with connected(ado_gateway(), token(SERVICE), mode) as session:
        tools = by_name((await session.list_tools()).tools)
    # A read caller is shown no write; the one ADO write is the source enable (ADR-070).
    assert set(tools) == {s.name for s in ADO_TOOLS if s.role is Role.READ}
    repo = tools["ado.git.get_repository"]
    assert repo.input_schema["required"] == ["project", "repository"]
    assert repo.output_schema is not None
    assert repo.annotations is not None
    hints = (
        repo.annotations.read_only_hint,
        repo.annotations.destructive_hint,
        repo.annotations.idempotent_hint,
    )
    assert hints == (True, False, True)
    assert repo.description == spec("ado.git.get_repository").description


async def test_tool_list_is_never_shared_between_callers() -> None:
    async with connected(ado_gateway(), token(SERVICE), "2026-07-28") as session:
        listed = await session.list_tools()
    assert (listed.ttl_ms, listed.cache_scope) == (0, "private")


async def test_agent_sees_only_its_skill_tools() -> None:
    tools: SkillGrants = {"ado.core.list_projects": {}}
    agent = caller(tool_allowlist_hash=tool_allowlist_hash(tools))
    async with connected(ado_gateway(skill_tools={SKILL: tools}), token(agent)) as session:
        listed = (await session.list_tools()).tools
    assert [t.name for t in listed] == ["ado.core.list_projects"]


@pytest.mark.parametrize("mode", MODES)
async def test_call_returns_the_result_envelope_as_structured_content(mode: str) -> None:
    gw = ado_gateway(recorded("list_projects"))
    async with connected(gw, token(SERVICE), mode) as session:
        tools = by_name((await session.list_tools()).tools)
        result = await session.call_tool("ado.core.list_projects", {})
    body = result.structured_content
    assert not result.is_error
    assert body["status"] == "ok"
    assert [p["name"] for p in body["data"]["items"]][:2] == ["Payments", "test1"]
    assert body["ledger_id"] == "1"
    schema = tools["ado.core.list_projects"].output_schema
    assert schema is not None
    Draft202012Validator(schema).validate(body)


def text_of(result: CallToolResult) -> Any:
    (content,) = result.content
    assert content.type == "text"
    return json.loads(content.text)


async def test_text_content_carries_the_same_envelope() -> None:
    async with connected(ado_gateway(recorded("list_projects")), token(SERVICE)) as session:
        result = await session.call_tool("ado.core.list_projects", {})
    assert text_of(result) == result.structured_content


@pytest.mark.parametrize("mode", MODES)
async def test_gateway_refusal_is_a_tool_error_and_is_recorded(mode: str) -> None:
    ledger = InMemoryLedger()
    async with connected(ado_gateway(ledger=ledger), token(SERVICE), mode) as session:
        result = await session.call_tool("ado.git.list_repos", {"project": "test1"})
    assert result.is_error
    assert result.structured_content["error"]["code"] == "SCOPE_DENIED"
    (row,) = await ledger.read()
    assert (row.entry.tool, row.entry.outcome) == ("ado.git.list_repos", "error:SCOPE_DENIED")


async def test_invalid_arguments_reach_the_pipeline_and_are_recorded() -> None:
    ledger = InMemoryLedger()
    async with connected(ado_gateway(ledger=ledger), token(SERVICE)) as session:
        result = await session.call_tool("ado.git.list_repos", {"project": "a/b"})
    assert result.structured_content["error"]["code"] == "SCHEMA_INVALID"
    assert len(await ledger.read()) == 1


async def test_invalid_token_on_a_call_is_refused_and_recorded() -> None:
    ledger = InMemoryLedger()
    async with connected(ado_gateway(ledger=ledger), "not-a-token") as session:
        result = await session.call_tool("ado.core.list_projects", {})
    assert result.is_error
    assert result.structured_content["error"]["code"] == "AUTHZ_DENIED"
    (row,) = await ledger.read()
    assert row.entry.principal == "unauthenticated"


async def test_invalid_token_on_a_list_is_an_error_without_tools() -> None:
    async with connected(ado_gateway(), "not-a-token") as session:
        with pytest.raises(MCPError, match="caller token is invalid") as caught:
            await session.list_tools()
    assert caught.value.error.code == INVALID_REQUEST


async def test_tool_bug_is_an_internal_error_that_hides_the_details() -> None:
    gw = gateway(clients={})
    async with connected(gw, token(SERVICE)) as session:
        with pytest.raises(MCPError) as caught:
            await session.call_tool("ado.git.broken", {"project": "p", "repository": "r"})
    assert "bug in tool" not in str(caught.value)
    assert (caught.value.error.code, caught.value.error.message) == (
        INTERNAL_ERROR,
        "internal error",
    )


@pytest.mark.parametrize("method", ["POST", "GET", "DELETE"])
async def test_request_without_a_bearer_token_gets_401(method: str) -> None:
    async with http(ado_gateway(), {}) as client:
        response = await client.request(method, "/mcp")
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("value", ["Basic eDp5", "Bearer ", "Bearer"])
async def test_authorization_without_a_bearer_token_gets_401(value: str) -> None:
    async with http(ado_gateway(), {"Authorization": value}) as client:
        response = await client.post("/mcp", json={})
    assert response.status_code == 401


def initialize() -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    }


ACCEPT = {"Accept": "application/json, text/event-stream"}


async def test_server_keeps_no_session_and_answers_in_json() -> None:
    headers = {"Authorization": f"Bearer {token(SERVICE)}", **ACCEPT}
    async with http(ado_gateway(), headers) as client:
        response = await client.post("/mcp", json=initialize())
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert "mcp-session-id" not in response.headers


async def test_loopback_server_refuses_other_host_names() -> None:
    headers = {"Authorization": f"Bearer {token(SERVICE)}", "Host": "attacker.example", **ACCEPT}
    async with http(ado_gateway(), headers) as client:
        response = await client.post("/mcp", json=initialize())
    assert response.status_code == 421


async def test_dry_run_plan_matches_the_published_output_schema() -> None:
    planner = worker(manifest_hash=None, operation_id=None, dry_run=True)
    async with connected(gateway(), token(planner)) as session:
        result = await session.call_tool(
            "github.repos.update", {"repo": "payments-api", "new_name": "payments"}
        )
    assert not result.is_error
    assert result.structured_content["data"]["would"] == "update"


async def test_call_without_arguments_is_a_call_with_none() -> None:
    headers = {"Authorization": f"Bearer {token(SERVICE)}", **ACCEPT}
    call = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "ado.core.list_projects"},
    }
    async with http(ado_gateway(recorded("list_projects")), headers) as client:
        await client.post("/mcp", json=initialize())
        response = await client.post(
            "/mcp", json=call, headers={"MCP-Protocol-Version": "2025-11-25"}
        )
    result = response.json()["result"]
    assert (result["isError"], result["structuredContent"]["status"]) == (False, "ok")
