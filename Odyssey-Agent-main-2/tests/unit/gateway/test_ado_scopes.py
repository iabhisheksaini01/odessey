from typing import Any

import httpx
import pytest
from ado_replay import ORG, AdoReplay, ado_client
from gateway_fakes import caller
from urmp_contracts.envelopes import Role
from urmp_contracts.tools.ado import TokenScopes
from urmp_gateway.registry import ToolContext, ToolRegistry
from urmp_gateway.toolboxes.ado import ADO_TOOLS
from urmp_gateway.toolboxes.ado.scopes import AREAS, SCOPE_CHECK

pytestmark = pytest.mark.unit

# The source token's scopes, checked before discovery (doc 10, 6.1). One cheap probe per PAT
# scope area; ADO answers 401 when the token lacks the area's scope (observed on the live org
# with a token narrowed to Code and Work Items, 2026-12-13).
PROJECT_ID = "6ce954b1-ce1f-45d1-b94d-e6bf2464ba2c"
PROJECTS = {"count": 1, "value": [{"id": PROJECT_ID, "name": "Payments"}]}
NO_PROJECTS: dict[str, Any] = {"count": 0, "value": []}
PROBES = {
    "project": "/_apis/projects",
    "graph": f"/_apis/graph/descriptors/{PROJECT_ID}",
    "identity": "/_apis/identities",
    "code": f"/{PROJECT_ID}/_apis/git/repositories/urmp-scope-probe",
    "build": f"/{PROJECT_ID}/_apis/build/definitions",
    "wiki": f"/{PROJECT_ID}/_apis/wiki/wikis/urmp-scope-probe",
    "work": "/_apis/work/processes",
    "analytics": "/_odata/v4.0-preview/Projects",
    "extensions": "/_apis/extensionmanagement/installedextensionsbyname/urmp/scope-probe",
    "security": "/_apis/accesscontrollists/2e9eb7ed-3c0a-47d4-87c1-0ffdd275fd87",
    "hooks": "/_apis/hooks/subscriptions/6f1d1c3e-7b2a-4d8e-9c41-2a5b0e3f9d17",
    "tokens": "/_apis/tokenadmin/personalaccesstokens/aad.dXJtcC1zY29wZS1wcm9iZQ",
}
# What the live org answered with a token holding every scope.
GRANTED = {"project": 200, "graph": 200, "identity": 200, "code": 404, "build": 200,
           "wiki": 404, "work": 200, "analytics": 200, "extensions": 404, "security": 200,
           "hooks": 404, "tokens": 400}  # fmt: skip


def answer(status: int, body: Any = None) -> httpx.Response:
    if status == 200:
        return httpx.Response(200, json=body if body is not None else {"value": []})
    return httpx.Response(status, json={"message": "fixture", "typeKey": "Fixture"})


def replay(statuses: dict[str, int], projects: Any = PROJECTS) -> AdoReplay:
    routes: dict[str, httpx.Response] = {}
    for area, path in PROBES.items():
        status = statuses.get(area, GRANTED[area])
        routes[path] = answer(status, projects if area == "project" else None)
    return AdoReplay(routes)


async def check(found: AdoReplay) -> TokenScopes:
    spec = ToolRegistry.from_specs(ADO_TOOLS).get(SCOPE_CHECK)
    assert spec is not None
    ctx = ToolContext(
        caller=caller(principal="service:resolver", skill=None, tool_allowlist_hash=None),
        tool=spec.name,
        endpoint_class=spec.endpoint_class,
        clients={"ado": ado_client(found)},
    )
    result = await spec.fn(ctx, spec.input_model.model_validate({}))
    assert isinstance(result, TokenScopes)
    return result


def by_area(scopes: TokenScopes) -> dict[str, bool | None]:
    return {a.area: a.granted for a in scopes.areas}


class TestCheck:
    async def test_a_token_with_every_scope_is_granted_every_area(self) -> None:
        scopes = await check(replay({}))
        assert set(by_area(scopes).values()) == {True}

    async def test_401_and_403_mean_the_scope_is_missing(self) -> None:
        scopes = await check(replay({"graph": 401, "wiki": 403}))
        found = by_area(scopes)
        assert (found["graph"], found["wiki"], found["code"]) == (False, False, True)
        graph = next(a for a in scopes.areas if a.area == "graph")
        assert (graph.scope, graph.status) == ("Graph (Read)", 401)

    async def test_a_404_for_the_probe_name_proves_the_scope(self) -> None:
        scopes = await check(replay({}))
        code = next(a for a in scopes.areas if a.area == "code")
        assert (code.status, code.granted) == (404, True)

    async def test_project_level_probes_are_not_run_without_a_project(self) -> None:
        found = replay({}, projects=NO_PROJECTS)
        scopes = await check(found)
        areas = by_area(scopes)
        assert (areas["build"], areas["code"], areas["wiki"], areas["graph"]) == (None,) * 4
        assert areas["project"] is True
        assert not any(PROJECT_ID in r.url.path for r in found.requests)

    async def test_project_level_probes_are_not_run_when_projects_are_refused(self) -> None:
        scopes = await check(replay({"project": 401}))
        areas = by_area(scopes)
        assert (areas["project"], areas["build"]) == (False, None)

    async def test_each_probe_asks_for_little(self) -> None:
        found = replay({})
        await check(found)
        params = {r.url.path.removeprefix(f"/{ORG}"): dict(r.url.params) for r in found.requests}
        assert params["/_apis/projects"]["$top"] == "1"
        assert params[PROBES["build"]]["$top"] == "1"
        assert params[PROBES["analytics"]]["$top"] == "1"
        assert params[PROBES["identity"]]["filterValue"] == "urmp-scope-probe"
        assert ("token", "urmp-scope-probe") in params[PROBES["security"]].items()
        assert len(found.requests) == len(PROBES)

    async def test_a_server_error_is_not_taken_as_an_answer(self) -> None:
        with pytest.raises(Exception, match="500"):
            await check(replay({"work": 500}))


class TestAreas:
    def test_every_ado_read_tool_is_in_an_area(self) -> None:
        # Connection data answers any valid token; the check itself needs no scope of its own.
        free = {"ado.core.get_connection_data", "ado.core.get_org_region", SCOPE_CHECK}
        reads = {s.name for s in ADO_TOOLS if s.role is Role.READ} - free
        covered = {tool for area in AREAS for tool in area.tools}
        assert reads - covered == set()
        assert covered - {s.name for s in ADO_TOOLS} == set()

    def test_the_check_is_a_read_any_caller_may_make(self) -> None:
        spec = ToolRegistry.from_specs(ADO_TOOLS).get(SCOPE_CHECK)
        assert spec is not None
        assert spec.role is Role.READ
