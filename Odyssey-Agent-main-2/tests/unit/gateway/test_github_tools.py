import json
from typing import Any

import httpx
import pytest
from github_replay import ORG, GitHubReplay, call, fixture, recorded, replayed
from pydantic import ValidationError
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role, ToolErrorCode
from urmp_contracts.tools.github import GitHubMeta, Organization, OrgNameArgs
from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.rates import RATE_LIMITS, check_endpoint_classes
from urmp_gateway.pipeline.scope import Scope
from urmp_gateway.registry import ToolRegistry
from urmp_gateway.toolboxes import GATEWAY_TOOLS
from urmp_gateway.toolboxes.ado import ADO_TOOLS
from urmp_gateway.toolboxes.bulk import BULK_TOOLS
from urmp_gateway.toolboxes.github import GITHUB_TOOLS
from urmp_gateway.toolboxes.github.gei import GEI_TOOLS
from urmp_gateway.toolboxes.github.lfs import LFS_TOOLS
from urmp_gateway.toolboxes.github.mannequins import MANNEQUIN_TOOLS
from urmp_gateway.toolboxes.policy import POLICY_TOOLS

pytestmark = pytest.mark.unit


def body(name: str) -> Any:
    return fixture(name)["body"]


SANDBOX_READS = (
    "find_repo", "find_file", "find_branch", "find_force_push", "find_pull", "find_merge",
    "read_check",
)  # fmt: skip
SANDBOX_WRITES = (
    "create_repo", "delete_repo", "put_file", "create_branch", "force_push", "open_pr", "merge_pr",
)  # fmt: skip


class TestRegistry:
    def test_the_github_tools_built_so_far(self) -> None:
        registry = ToolRegistry.from_specs(GITHUB_TOOLS)
        assert {s.name: (s.role, s.domain) for s in registry.all()} == {
            "github.meta.get": (Role.READ, Domain.GOVERNANCE),
            "github.issue_types.list": (Role.READ, Domain.WORK_TRACKING),
            "github.issue_types.get": (Role.READ, Domain.WORK_TRACKING),
            "github.issue_types.put": (Role.EXECUTE, Domain.WORK_TRACKING),
            "github.orgs.get": (Role.READ, Domain.GOVERNANCE),
            "github.orgs.get_baseline": (Role.READ, Domain.GOVERNANCE),
            "github.orgs.update_baseline": (Role.EXECUTE, Domain.GOVERNANCE),
            "github.custom_properties.get": (Role.READ, Domain.GOVERNANCE),
            "github.custom_properties.put": (Role.EXECUTE, Domain.GOVERNANCE),
            "github.orgs.list_members": (Role.READ, Domain.IDENTITY),
            "github.orgs.list_saml_identities": (Role.READ, Domain.IDENTITY),
            "identity.attested.lookup": (Role.READ, Domain.IDENTITY),
            "github.teams.list": (Role.READ, Domain.IDENTITY),
            "github.repos.list": (Role.READ, Domain.CODE),
            "github.rulesets.list": (Role.READ, Domain.CODE),
            "github.custom_properties.get_schema": (Role.READ, Domain.GOVERNANCE),
            "github.orgs.list_invitations": (Role.READ, Domain.IDENTITY),
            "github.teams.get": (Role.READ, Domain.IDENTITY),
            "github.teams.put": (Role.EXECUTE, Domain.IDENTITY),
            "github.teams.get_repos": (Role.READ, Domain.IDENTITY),
            "github.teams.grant_repos": (Role.EXECUTE, Domain.IDENTITY),
            "github.teams.find": (Role.READ, Domain.IDENTITY),
            "github.teams.delete": (Role.EXECUTE, Domain.IDENTITY),
            "github.repos.get": (Role.READ, Domain.CODE),
            "github.repos.delete": (Role.EXECUTE, Domain.CODE),
            "github.repos.get_properties": (Role.READ, Domain.GOVERNANCE),
            "github.repos.set_properties": (Role.EXECUTE, Domain.GOVERNANCE),
            "github.repos.get_settings": (Role.READ, Domain.CODE),
            "github.repos.update": (Role.EXECUTE, Domain.CODE),
            "github.repos.create_placeholder": (Role.EXECUTE, Domain.CODE),
            "github.collaborators.list": (Role.READ, Domain.ACCESS),
            "github.repos.get_collaborator": (Role.READ, Domain.ACCESS),
            "github.repos.add_collaborator": (Role.EXECUTE, Domain.ACCESS),
            "github.hooks.list": (Role.READ, Domain.INTEGRATIONS),
            "github.hooks.get": (Role.READ, Domain.INTEGRATIONS),
            "github.hooks.create": (Role.EXECUTE, Domain.INTEGRATIONS),
            "github.hooks.find": (Role.READ, Domain.INTEGRATIONS),
            "github.hooks.delete": (Role.EXECUTE, Domain.INTEGRATIONS),
            "github.codeowners.list": (Role.READ, Domain.ACCESS),
            "github.codeowners.get": (Role.READ, Domain.ACCESS),
            "github.codeowners.propose": (Role.EXECUTE, Domain.ACCESS),
            "github.rulesets.get": (Role.READ, Domain.CODE),
            "github.rulesets.put": (Role.EXECUTE, Domain.CODE),
            "github.rulesets.find": (Role.READ, Domain.CODE),
            "github.rulesets.delete": (Role.EXECUTE, Domain.CODE),
            "github.orgs.find_invitation": (Role.READ, Domain.IDENTITY),
            "github.orgs.invite": (Role.EXECUTE, Domain.IDENTITY),
            "github.orgs.pending_invitation": (Role.READ, Domain.IDENTITY),
            "github.orgs.cancel_invitation": (Role.EXECUTE, Domain.IDENTITY),
            **{f"github.sandbox.{name}": (Role.READ, Domain.CODE) for name in SANDBOX_READS},
            **{f"github.sandbox.{name}": (Role.EXECUTE, Domain.CODE) for name in SANDBOX_WRITES},
        }

    # The rule sandbox's tools are its alone (ADR-065); no other tool is.
    def test_only_the_sandbox_tools_are_sandbox_only(self) -> None:
        registry = ToolRegistry.from_specs(GITHUB_TOOLS)
        assert {s.name for s in registry.all() if s.sandbox_only} == {
            f"github.sandbox.{name}" for name in (*SANDBOX_READS, *SANDBOX_WRITES)
        }

    def test_reads_are_on_the_read_budget_and_writes_on_the_write_budget(self) -> None:
        registry = ToolRegistry.from_specs(GITHUB_TOOLS)
        check_endpoint_classes(registry, RATE_LIMITS)
        assert {(s.role, s.endpoint_class) for s in registry.all()} == {
            (Role.READ, "github.rest.read"),
            (Role.READ, "github.graphql"),
            (Role.EXECUTE, "github.rest.write"),
        }

    def test_the_gateway_serves_ado_github_bulk_and_policy_tools(self) -> None:
        tools = (
            *ADO_TOOLS,
            *GITHUB_TOOLS,
            *BULK_TOOLS,
            *GEI_TOOLS,
            *LFS_TOOLS,
            *MANNEQUIN_TOOLS,
            *POLICY_TOOLS,
        )
        assert tools == GATEWAY_TOOLS

    def test_an_org_read_is_scoped_to_the_named_org(self) -> None:
        spec = ToolRegistry.from_specs(GITHUB_TOOLS).get("github.orgs.get")
        assert spec is not None
        assert spec.scope(OrgNameArgs(org="other-org")) == Scope(provider="github", org="other-org")

    def test_meta_is_scoped_to_the_home_org(self) -> None:
        spec = ToolRegistry.from_specs(GITHUB_TOOLS).get("github.meta.get")
        assert spec is not None
        assert spec.scope(spec.input_model()) == Scope(provider="github")

    def test_an_org_name_github_cannot_have_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            OrgNameArgs(org="../repos")


class TestMeta:
    async def test_github_com_has_no_installed_version(self) -> None:
        meta = await call(recorded("meta"), "github.meta.get")
        assert meta == GitHubMeta(installed_version=None)

    async def test_a_server_names_its_installed_version(self) -> None:
        raw = {**body("meta"), "installed_version": "3.17.2"}
        meta = await call(GitHubReplay({"/meta": replayed("meta", raw)}), "github.meta.get")
        assert meta == GitHubMeta(installed_version="3.17.2")


class TestOrgs:
    async def test_reads_the_org_and_its_plan(self) -> None:
        replay = recorded("get_org")
        org = await call(replay, "github.orgs.get", org=ORG)
        assert org == Organization(id=body("get_org")["id"], login=ORG, plan="enterprise")
        assert replay.requests[0].url.path == f"/orgs/{ORG}"

    async def test_a_plan_the_token_cannot_see_is_unknown(self) -> None:
        raw = {k: v for k, v in body("get_org").items() if k != "plan"}
        replay = GitHubReplay({f"/orgs/{ORG}": replayed("get_org", raw)})
        org = await call(replay, "github.orgs.get", org=ORG)
        assert isinstance(org, Organization)
        assert org.plan is None

    async def test_a_missing_org_is_not_found(self) -> None:
        replay = GitHubReplay({"/orgs/gone": httpx.Response(404, json={"message": "Not Found"})})
        with pytest.raises(GatewayError) as caught:
            await call(replay, "github.orgs.get", org="gone")
        assert caught.value.code is ToolErrorCode.NOT_FOUND

    async def test_an_org_without_an_id_is_unreadable(self) -> None:
        raw = {k: v for k, v in body("get_org").items() if k != "id"}
        replay = GitHubReplay({f"/orgs/{ORG}": replayed("get_org", raw)})
        with pytest.raises(GatewayError) as caught:
            await call(replay, "github.orgs.get", org=ORG)
        assert caught.value.code is ToolErrorCode.UNREADABLE


MEMBERS = f"/orgs/{ORG}/members"


class Sequenced:
    def __init__(self, *responses: httpx.Response) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.responses.pop(0)


async def run(handler: Any, tool: str) -> Any:
    return await call(handler, tool, org=ORG)


def member(login: str, n: int) -> dict[str, Any]:
    return {"login": login, "id": n, "type": "User"}


# The target organization's people (doc 10, 8.3; ADR-053).
class TestMembers:
    async def test_admins_and_members_are_listed_with_their_role(self) -> None:
        handler = Sequenced(
            httpx.Response(200, json=[member("owner-a", 1)]),
            httpx.Response(200, json=[member("Dev-B", 2)]),
        )
        out = await run(handler, "github.orgs.list_members")
        assert [(m.login, m.role) for m in out.items] == [("Dev-B", "member"), ("owner-a", "admin")]
        assert [r.url.params["role"] for r in handler.requests] == ["admin", "member"]

    async def test_every_page_is_read(self) -> None:
        link = f'<https://api.github.com{MEMBERS}?role=admin&per_page=100&page=2>; rel="next"'
        handler = Sequenced(
            httpx.Response(200, json=[member("a", 1)], headers={"link": link}),
            httpx.Response(200, json=[member("b", 2)]),
            httpx.Response(200, json=[]),
        )
        out = await run(handler, "github.orgs.list_members")
        assert [m.login for m in out.items] == ["a", "b"]


def saml_page(nodes: list[dict[str, Any]], after: str | None = None) -> httpx.Response:
    info = {"hasNextPage": after is not None, "endCursor": after}
    identities = {"pageInfo": info, "nodes": nodes}
    org = {"samlIdentityProvider": {"externalIdentities": identities}}
    return httpx.Response(200, json={"data": {"organization": org}})


def node(name_id: str, login: str | None) -> dict[str, Any]:
    return {"samlIdentity": {"nameId": name_id}, "user": {"login": login} if login else None}


class TestSamlIdentities:
    async def test_an_organization_without_sso_has_none(self) -> None:
        handler = Sequenced(httpx.Response(200, json={"data": {"organization": {
            "samlIdentityProvider": None}}}))  # fmt: skip
        out = await run(handler, "github.orgs.list_saml_identities")
        assert (out.available, out.items) == (False, ())

    async def test_identities_are_read_page_by_page(self) -> None:
        handler = Sequenced(
            saml_page([node("a@example.invalid", "login-a")], after="c1"),
            saml_page([node("b@example.invalid", None)]),
        )
        out = await run(handler, "github.orgs.list_saml_identities")
        assert out.available is True
        assert [(i.name_id, i.login) for i in out.items] == [
            ("a@example.invalid", "login-a"), ("b@example.invalid", None),
        ]  # fmt: skip
        second = json.loads(handler.requests[1].content)
        assert second["variables"]["after"] == "c1"

    async def test_graphql_errors_are_unreadable(self) -> None:
        handler = Sequenced(httpx.Response(200, json={"errors": [{"message": "no access"}]}))
        with pytest.raises(GatewayError) as caught:
            await run(handler, "github.orgs.list_saml_identities")
        assert caught.value.code is ToolErrorCode.UNREADABLE
