import hashlib
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from ado_replay import SERVICE
from github_replay import ORG, github_client
from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import ToolErrorCode
from urmp_contracts.tools.github import (
    CustomProperties,
    OrgInvitations,
    TargetRepos,
    TargetRulesets,
    TargetTeams,
)
from urmp_gateway.errors import GatewayError
from urmp_gateway.registry import ToolContext, ToolRegistry
from urmp_gateway.toolboxes.github import GITHUB_TOOLS

pytestmark = pytest.mark.unit

# The snapshot's reads of the target organization (doc 10, 9.1; ADR-055), on bodies shaped as the
# POC target returned them. Each tool takes the organization alone and returns all of one kind.
Route = Callable[[httpx.Request], Any]


class Fake:
    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        found = self.routes.get(request.url.path)
        if found is None:
            raise AssertionError(f"unexpected request {request.method} {request.url.path}")
        body = found(request) if callable(found) else found
        if isinstance(body, httpx.Response):
            return body
        return httpx.Response(200, json=body)


async def call(fake: Fake, tool: str) -> ContractModel:
    target = ToolRegistry.from_specs(GITHUB_TOOLS).get(tool)
    assert target is not None, f"no tool {tool}"
    ctx = ToolContext(
        caller=SERVICE,
        tool=target.name,
        endpoint_class=target.endpoint_class,
        clients={"github": github_client(fake)},
    )
    return await target.fn(ctx, target.input_model.model_validate({"org": ORG}))


def user(login: str, number: int) -> dict[str, Any]:
    return {"login": login, "id": number, "type": "User", "site_admin": False}


def by_role(**people: list[dict[str, Any]]) -> Route:
    return lambda request: people.get(request.url.params["role"], [])


TEAM = {"id": 11, "slug": "payments", "name": "payments", "privacy": "closed", "parent": None,
        "node_id": "T_1", "description": "Made by hand", "permission": "pull"}  # fmt: skip
CHILD = {**TEAM, "id": 12, "slug": "payments-leads", "name": "Payments Leads",
         "parent": {"slug": "payments", "id": 11}}  # fmt: skip


class TestTeams:
    async def test_each_team_has_its_members_by_role_and_its_repositories(self) -> None:
        fake = Fake({
            f"/orgs/{ORG}/teams": [TEAM, CHILD],
            f"/orgs/{ORG}/teams/payments/members": by_role(
                maintainer=[user("owner-gh", 1)], member=[user("dev-gh", 2)]),
            f"/orgs/{ORG}/teams/payments/repos": [{"name": "payments-api", "role_name": "write"}],
            f"/orgs/{ORG}/teams/payments-leads/members": by_role(),
            f"/orgs/{ORG}/teams/payments-leads/repos": [],
        })  # fmt: skip
        found = await call(fake, "github.teams.list")
        assert isinstance(found, TargetTeams)
        payments, leads = found.items
        assert [(m.login, m.role) for m in payments.members] == [
            ("dev-gh", "member"),
            ("owner-gh", "maintainer"),
        ]
        assert [(r.name, r.role) for r in payments.repos] == [("payments-api", "write")]
        assert (leads.slug, leads.parent, leads.members) == ("payments-leads", "payments", ())

    async def test_no_teams_is_an_empty_list(self) -> None:
        found = await call(Fake({f"/orgs/{ORG}/teams": []}), "github.teams.list")
        assert found == TargetTeams(items=())


def repo(name: str, number: int, **changes: Any) -> dict[str, Any]:
    base = {"name": name, "id": number, "visibility": "private", "archived": False,
            "default_branch": "main", "size": 0, "full_name": f"{ORG}/{name}",
            "custom_properties": {"ado_project": "Payments"}}  # fmt: skip
    return {**base, **changes}


class TestRepos:
    async def test_a_repository_without_branches_is_empty_whatever_its_size(self) -> None:
        fake = Fake({
            f"/orgs/{ORG}/repos": [repo("common-lib", 2), repo("drift-test", 3)],
            f"/repos/{ORG}/common-lib/branches": [{"name": "main"}],
            f"/repos/{ORG}/drift-test/branches": [],
        })  # fmt: skip
        found = await call(fake, "github.repos.list")
        assert isinstance(found, TargetRepos)
        assert [(r.name, r.empty) for r in found.items] == [
            ("common-lib", False),
            ("drift-test", True),
        ]
        assert found.items[0].custom_properties == {"ado_project": "Payments"}

    async def test_emptiness_reads_one_branch_only(self) -> None:
        fake = Fake({
            f"/orgs/{ORG}/repos": [repo("common-lib", 2)],
            f"/repos/{ORG}/common-lib/branches": [{"name": "main"}],
        })  # fmt: skip
        await call(fake, "github.repos.list")
        (branches,) = [r for r in fake.requests if r.url.path.endswith("/branches")]
        assert branches.url.params["per_page"] == "1"

    async def test_repositories_are_read_past_the_first_page(self) -> None:
        second = f"https://api.github.com/orgs/{ORG}/repos?per_page=100&page=2"
        pages = iter([
            httpx.Response(200, json=[repo("a", 1)], headers={"link": f'<{second}>; rel="next"'}),
            httpx.Response(200, json=[repo("b", 2)]),
        ])  # fmt: skip
        fake = Fake({
            f"/orgs/{ORG}/repos": lambda request: next(pages),
            f"/repos/{ORG}/a/branches": [], f"/repos/{ORG}/b/branches": [],
        })  # fmt: skip
        found = await call(fake, "github.repos.list")
        assert isinstance(found, TargetRepos)
        assert [r.name for r in found.items] == ["a", "b"]


# require_extra_approval_for_unattributed_changes is newer than GitHub's ruleset docs.
PULL_REQUEST: dict[str, Any] = {
    "required_approving_review_count": 1,
    "require_extra_approval_for_unattributed_changes": True,
}
RULES = [{"type": "deletion"}, {"type": "pull_request", "parameters": PULL_REQUEST}]


def ruleset(number: int, name: str, source_type: str) -> dict[str, Any]:
    return {"id": number, "name": name, "target": "branch", "enforcement": "active",
            "source_type": source_type, "source": ORG, "node_id": "RRS_1",
            "created_at": "2026-12-09T00:00:00Z", "_links": {}}  # fmt: skip


def detail(summary: dict[str, Any]) -> dict[str, Any]:
    return {**summary, "rules": RULES, "bypass_actors": [],
            "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
            "current_user_can_bypass": "never"}  # fmt: skip


class TestRulesets:
    def routes(self) -> dict[str, Any]:
        org_set = ruleset(1, "[urmp] org", "Organization")
        repo_set = ruleset(2, "[urmp] main-protection", "Repository")
        return {
            f"/orgs/{ORG}/rulesets": [org_set],
            f"/orgs/{ORG}/rulesets/1": detail(org_set),
            f"/orgs/{ORG}/repos": [repo("drift-test", 3), repo("common-lib", 2)],
            f"/repos/{ORG}/drift-test/rulesets": [repo_set],
            f"/repos/{ORG}/drift-test/rulesets/2": detail(repo_set),
            f"/repos/{ORG}/common-lib/rulesets": [],
        }

    async def test_org_and_repository_rulesets_come_with_their_rules(self) -> None:
        found = await call(Fake(self.routes()), "github.rulesets.list")
        assert isinstance(found, TargetRulesets)
        assert [(r.name, r.repository, r.source_type) for r in found.items] == [
            ("[urmp] org", None, "Organization"),
            ("[urmp] main-protection", "drift-test", "Repository"),
        ]
        rules = found.items[1].rules
        assert [r.type for r in rules] == ["deletion", "pull_request"]
        assert rules[1].parameters == PULL_REQUEST

    async def test_a_repository_lists_only_its_own_rulesets(self) -> None:
        fake = Fake(self.routes())
        await call(fake, "github.rulesets.list")
        listed = [r for r in fake.requests if r.url.path.endswith("/drift-test/rulesets")]
        assert [r.url.params["includes_parents"] for r in listed] == ["false"]


class TestCustomProperties:
    async def test_every_definition_is_read_in_one_call(self) -> None:
        fake = Fake({f"/orgs/{ORG}/properties/schema": [
            {"property_name": "ado_project", "value_type": "single_select", "required": False,
             "default_value": None, "description": "ADO project",
             "allowed_values": ["Payments", "Data"], "values_editable_by": "org_actors",
             "source_type": "organization", "url": "https://example.invalid"},
            {"property_name": "urmp_managed", "value_type": "true_false", "required": False,
             "default_value": None, "description": None, "allowed_values": None,
             "values_editable_by": None},
        ]})  # fmt: skip
        found = await call(fake, "github.custom_properties.get_schema")
        assert isinstance(found, CustomProperties)
        assert [(p.property_name, p.allowed_values) for p in found.items] == [
            ("ado_project", ("Payments", "Data")),
            ("urmp_managed", None),
        ]


class TestInvitations:
    async def test_an_address_is_kept_only_as_its_hash(self) -> None:
        fake = Fake({f"/orgs/{ORG}/invitations": [
            {"id": 7, "login": None, "email": "New.Person@Example.Invalid", "role": "direct_member",
             "team_count": 1, "inviter": user("owner-gh", 1)},
            {"id": 8, "login": "dev-gh", "email": None, "role": "admin", "team_count": 0},
        ]})  # fmt: skip
        found = await call(fake, "github.orgs.list_invitations")
        assert isinstance(found, OrgInvitations)
        by_email, by_login = found.items
        digest = hashlib.sha256(b"new.person@example.invalid").hexdigest()
        assert (by_email.login, by_email.email_sha256) == (None, f"sha256:{digest}")
        assert "Example.Invalid" not in found.model_dump_json()
        assert (by_login.login, by_login.email_sha256, by_login.role) == ("dev-gh", None, "admin")

    async def test_a_body_that_is_not_a_list_is_unreadable(self) -> None:
        fake = Fake({f"/orgs/{ORG}/invitations": {"message": "odd"}})
        with pytest.raises(GatewayError) as caught:
            await call(fake, "github.orgs.list_invitations")
        assert caught.value.code is ToolErrorCode.UNREADABLE
