import base64
import json
import re
from typing import Any

import httpx
import pytest
from ado_replay import SERVICE
from github_replay import ORG, github_client
from repo_layout import SKILLS_DIR
from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import (
    Role,
    ToolErrorCode,
    WouldAction,
    WouldResult,
    request_body_hash,
)
from urmp_contracts.skill_pack import load_skill_pack
from urmp_contracts.tools.github import (
    InvitationPending,
    InvitationRef,
    InviteRequest,
    IssueTypeState,
    OrgNameArgs,
    PlaceholderRepo,
    RepoImport,
    RepoProperties,
    RepoRef,
    RepoSettings,
    RepoState,
    RulesetRef,
    RulesetState,
    TargetIssueTypes,
    TeamMember,
    TeamPresence,
    TeamRef,
    TeamRepo,
    TeamRepoGrants,
    TeamState,
)
from urmp_gateway.errors import GatewayError
from urmp_gateway.registry import ToolContext, ToolRegistry
from urmp_gateway.toolboxes.ado import ADO_TOOLS
from urmp_gateway.toolboxes.github import GITHUB_TOOLS
from urmp_gateway.toolboxes.github.gei import GEI_TOOLS
from urmp_gateway.toolboxes.github.lfs import LFS_TOOLS
from urmp_gateway.toolboxes.github.mannequins import MANNEQUIN_TOOLS
from urmp_gateway.toolboxes.github.repo_writes import settings_body
from urmp_gateway.toolboxes.github.ruleset_writes import ruleset_body

pytestmark = pytest.mark.unit

# The plan's writes (doc 10, 10.3; ADR-059), each against a small stateful GitHub: its dry run,
# the write sending what the dry run hashed, and a second dry run that finds nothing to do.
REGISTRY = ToolRegistry.from_specs(
    (*ADO_TOOLS, *GITHUB_TOOLS, *GEI_TOOLS, *LFS_TOOLS, *MANNEQUIN_TOOLS)
)
ORGS = f"/orgs/{ORG}"
R = f"/repos/{ORG}"


class Hub:
    def __init__(self) -> None:
        self.teams: dict[str, dict[str, Any]] = {}
        self.members: dict[str, dict[str, str]] = {}
        self.grants: dict[str, dict[str, str]] = {}
        self.repos: dict[str, dict[str, Any]] = {}
        self.rulesets: dict[str, dict[int, dict[str, Any]]] = {}
        self.invitations: list[dict[str, Any]] = []
        self.org_members: set[str] = set()
        # GitHub's defaults for every organization.
        self.issue_types: list[dict[str, Any]] = [
            {"id": n, "name": name, "color": color, "is_enabled": True, "description": "d"}
            for n, (name, color) in enumerate(
                [("Task", "yellow"), ("Bug", "red"), ("Feature", "blue")], start=1
            )
        ]
        self.sent: list[tuple[str, str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        body = json.loads(request.content) if request.content else None
        if method != "GET":
            self.sent.append((method, path, body))
        for pattern, handler in self.routes():
            match = re.fullmatch(pattern, path)
            if match:
                found: httpx.Response = handler(method, body, request, *match.groups())
                return found
        return httpx.Response(404, json={"message": "Not Found"})

    def routes(self) -> list[tuple[str, Any]]:
        return [
            (f"{ORGS}/teams", self.team_list),
            (f"{ORGS}/teams/([^/]+)", self.team),
            (f"{ORGS}/teams/([^/]+)/members", self.team_members),
            (f"{ORGS}/teams/([^/]+)/memberships/([^/]+)", self.membership),
            (f"{ORGS}/teams/([^/]+)/repos", self.team_repos),
            (f"{ORGS}/teams/([^/]+)/repos/{ORG}/([^/]+)", self.grant),
            (f"{ORGS}/repos", self.create_repo),
            (f"{R}/([^/]+)", self.repo),
            (f"{R}/([^/]+)/contents/README.md", self.readme),
            (f"{R}/([^/]+)/branches", self.branches),
            (f"{R}/([^/]+)/properties/values", self.properties),
            (f"{R}/([^/]+)/rulesets", self.ruleset_list),
            (f"{R}/([^/]+)/rulesets/(\\d+)", self.ruleset),
            (f"{ORGS}/invitations", self.invite),
            (f"{ORGS}/invitations/([0-9]+)", self.invitation),
            (f"{ORGS}/members/([^/]+)", self.org_member),
            ("/users/([^/]+)", lambda m, b, r, login: httpx.Response(200, json={"id": 77})),
            (f"{ORGS}/issue-types", self.issue_type_list),
            (f"{ORGS}/issue-types/(\\d+)", self.issue_type),
        ]

    def issue_type_list(self, method: str, body: Any, request: httpx.Request) -> httpx.Response:
        if method == "POST":
            if len(self.issue_types) >= 25:
                return httpx.Response(422, json={"message": "Validation Failed"})
            made = {"id": len(self.issue_types) + 1, "description": None, "color": None, **body}
            self.issue_types.append(made)
            return httpx.Response(200, json=made)
        return httpx.Response(200, json=self.issue_types)

    def issue_type(self, method: str, body: Any, request: httpx.Request, number: str) -> Any:
        found = next(t for t in self.issue_types if t["id"] == int(number))
        found.update(body)
        return httpx.Response(200, json=found)

    def team_list(self, method: str, body: Any, request: httpx.Request) -> httpx.Response:
        if method == "POST":
            # GitHub's create takes parent_team_id as an integer only: null is refused.
            if "parent_team_id" in body and body["parent_team_id"] is None:
                return httpx.Response(422, json={"message": "Invalid request."})
            slug = body["name"]
            parent = next(
                (t for t in self.teams.values() if t["id"] == body.get("parent_team_id")), None
            )
            self.teams[slug] = {"id": len(self.teams) + 1, "slug": slug, "privacy": body["privacy"],
                                "parent": {"slug": parent["slug"]} if parent else None}  # fmt: skip
            return httpx.Response(201, json=self.teams[slug])
        return httpx.Response(200, json=list(self.teams.values()))

    def team(self, method: str, body: Any, request: httpx.Request, slug: str) -> httpx.Response:
        if slug not in self.teams:
            return httpx.Response(404, json={"message": "Not Found"})
        if method == "PATCH":
            self.teams[slug]["privacy"] = body["privacy"]
        if method == "DELETE":
            del self.teams[slug]
            return httpx.Response(204)
        return httpx.Response(200, json=self.teams[slug])

    def team_members(self, method: str, body: Any, request: httpx.Request, slug: str) -> Any:
        role = request.url.params.get("role")
        found = [{"login": login} for login, r in self.members.get(slug, {}).items() if r == role]
        return httpx.Response(200, json=found)

    def membership(
        self, method: str, body: Any, request: httpx.Request, slug: str, login: str
    ) -> Any:
        self.members.setdefault(slug, {})[login] = body["role"]
        return httpx.Response(200, json={"role": body["role"]})

    def team_repos(self, method: str, body: Any, request: httpx.Request, slug: str) -> Any:
        names = {"pull": "read", "push": "write"}
        found = [
            {"name": n, "role_name": names.get(p, p)} for n, p in self.grants.get(slug, {}).items()
        ]
        return httpx.Response(200, json=found)

    def grant(self, method: str, body: Any, request: httpx.Request, slug: str, repo: str) -> Any:
        self.grants.setdefault(slug, {})[repo] = body["permission"]
        return httpx.Response(204)

    def repo(self, method: str, body: Any, request: httpx.Request, name: str) -> httpx.Response:
        if name not in self.repos:
            return httpx.Response(404, json={"message": "Not Found"})
        if method == "DELETE":
            del self.repos[name]
            return httpx.Response(204)
        repo = self.repos[name]
        if method == "PATCH":
            repo.update({k: v for k, v in body.items() if k in ("default_branch", "archived")})
        return httpx.Response(200, json={"name": name,
                                         "default_branch": repo.get("default_branch", "main"),
                                         "archived": repo.get("archived", False)})  # fmt: skip

    def create_repo(self, method: str, body: Any, request: httpx.Request) -> Any:
        self.repos[body["name"]] = {"branches": []}
        return httpx.Response(201, json={"name": body["name"]})

    def readme(self, method: str, body: Any, request: httpx.Request, name: str) -> Any:
        repo = self.repos[name]
        if method == "PUT":
            repo["readme"], repo["branches"] = body["content"], [{"name": "main"}]
            return httpx.Response(201, json={"content": {"path": "README.md"}})
        if "readme" not in repo:
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(200, json={"path": "README.md", "content": repo["readme"]})

    def branches(self, method: str, body: Any, request: httpx.Request, name: str) -> Any:
        return httpx.Response(200, json=self.repos[name].get("branches", []))

    def properties(self, method: str, body: Any, request: httpx.Request, name: str) -> Any:
        if name not in self.repos:
            return httpx.Response(404, json={"message": "Not Found"})
        values = self.repos[name].setdefault("properties", {})
        if method == "PATCH":
            values.update({p["property_name"]: p["value"] for p in body["properties"]})
            return httpx.Response(204)
        return httpx.Response(
            200, json=[{"property_name": k, "value": v} for k, v in values.items()]
        )

    def ruleset_list(self, method: str, body: Any, request: httpx.Request, repo: str) -> Any:
        if repo not in self.repos:
            return httpx.Response(404, json={"message": "Not Found"})
        sets = self.rulesets.setdefault(repo, {})
        if method == "POST":
            number = 100 + len(sets)
            sets[number] = {**body, "id": number}
            return httpx.Response(201, json=sets[number])
        return httpx.Response(200, json=[{"id": n, "name": s["name"]} for n, s in sets.items()])

    def ruleset(
        self, method: str, body: Any, request: httpx.Request, repo: str, number: str
    ) -> Any:
        sets = self.rulesets[repo]
        if method == "DELETE":
            del sets[int(number)]
            return httpx.Response(204)
        if method == "PUT":
            sets[int(number)] = {**body, "id": int(number)}
        return httpx.Response(200, json=sets[int(number)])

    def invite(self, method: str, body: Any, request: httpx.Request) -> httpx.Response:
        if method == "POST":
            self.invitations.append({"id": 1, "login": None, "role": body["role"],
                                     "email": body.get("email")})  # fmt: skip
            return httpx.Response(201, json=self.invitations[-1])
        return httpx.Response(200, json=self.invitations)

    def invitation(self, method: str, body: Any, request: httpx.Request, number: str) -> Any:
        self.invitations = [i for i in self.invitations if str(i["id"]) != number]
        return httpx.Response(204)

    def org_member(self, method: str, body: Any, request: httpx.Request, login: str) -> Any:
        return httpx.Response(204) if login in self.org_members else httpx.Response(404, json={})


def ctx(hub: Hub, tool: str) -> ToolContext:
    spec = REGISTRY.get(tool)
    assert spec is not None
    return ToolContext(caller=SERVICE, tool=spec.name, endpoint_class=spec.endpoint_class,
                       clients={"github": github_client(hub)})  # fmt: skip


async def plan(hub: Hub, tool: str, args: ContractModel) -> WouldResult:
    spec = REGISTRY.get(tool)
    assert spec is not None
    assert spec.dry_run is not None
    return await spec.dry_run(ctx(hub, tool), args)


async def run(hub: Hub, tool: str, args: ContractModel) -> ContractModel:
    spec = REGISTRY.get(tool)
    assert spec is not None
    return await spec.fn(ctx(hub, tool), args)


def test_every_plan_write_has_a_read_back_of_its_shape() -> None:
    writes = {
        "github.teams.put": "github.teams.get",
        "github.teams.grant_repos": "github.teams.get_repos",
        "github.repos.delete": "github.repos.get",
        "github.repos.set_properties": "github.repos.get_properties",
        "github.repos.update": "github.repos.get_settings",
        "github.repos.create_placeholder": "github.repos.get",
        "github.rulesets.put": "github.rulesets.get",
        "github.rulesets.delete": "github.rulesets.find",
        "github.orgs.invite": "github.orgs.find_invitation",
        "github.teams.delete": "github.teams.find",
        "github.orgs.cancel_invitation": "github.orgs.pending_invitation",
    }
    for write, read in writes.items():
        spec = REGISTRY.get(write)
        assert spec is not None
        assert (spec.role, spec.read_back, spec.endpoint_class) == (
            Role.EXECUTE, read, "github.rest.write",
        )  # fmt: skip

    gei = REGISTRY.get("bulk.gei.migrate_repo")
    assert gei is not None
    assert (gei.role, gei.read_back) == (Role.BULK, "bulk.gei.migrate_repo_status")


LEADS = TeamState(org=ORG, slug="payments-leads", parent="payments",
                  members=(TeamMember(login="dev-gh", role="member"),))  # fmt: skip


class TestTeams:
    # GitHub's create takes parent_team_id as an integer only and refuses null with 422, as the
    # target org answered live (ADR-068): a team without a parent sends no parent at all.
    async def test_a_team_without_a_parent_sends_no_parent(self) -> None:
        hub = Hub()
        await run(hub, "github.teams.put", TeamState(org=ORG, slug="payments"))
        posted = [b for m, p, b in hub.sent if m == "POST" and p == f"{ORGS}/teams"][-1]
        assert posted == {"name": "payments", "privacy": "closed"}

    # Writes only add (ADR-059): an existing team keeps its parent, as it keeps its members.
    async def test_an_existing_parent_is_kept_and_not_planned_away(self) -> None:
        hub = Hub()
        await run(hub, "github.teams.put", TeamState(org=ORG, slug="payments"))
        await run(hub, "github.teams.put", LEADS)
        unparented = LEADS.model_copy(update={"parent": None})
        assert (await plan(hub, "github.teams.put", unparented)).would is WouldAction.NOOP
        await run(hub, "github.teams.put", unparented)
        assert hub.teams["payments-leads"]["parent"] == {"slug": "payments"}

    async def test_a_child_team_waits_for_its_parent_created_earlier(self) -> None:
        planned = await plan(Hub(), "github.teams.put", LEADS)
        assert planned.would is WouldAction.CREATE
        assert [(p.check, p.status) for p in planned.preconditions] == [
            ("parent team exists", "pending")
        ]

    async def test_the_create_sends_what_the_plan_hashed_and_a_second_plan_is_a_noop(self) -> None:
        hub = Hub()
        await run(hub, "github.teams.put", TeamState(org=ORG, slug="payments"))
        planned = await plan(hub, "github.teams.put", LEADS)
        assert planned.request_preview is not None
        found = await run(hub, "github.teams.put", LEADS)
        assert isinstance(found, TeamState)
        assert (found.parent, found.members) == ("payments", LEADS.members)
        posted = [b for m, p, b in hub.sent if m == "POST" and p == f"{ORGS}/teams"][-1]
        # Doc 10, 12.1 (ADR-067): the plan hashes the body with the parent named; the write
        # sends that body with the parent's id looked up, and nothing else changed.
        named = REGISTRY.tools["github.teams.put"].request_body
        assert named is not None
        assert planned.request_preview.body_hash == request_body_hash(named(LEADS))
        assert posted == {**named(LEADS), "parent_team_id": hub.teams["payments"]["id"]}
        assert (await plan(hub, "github.teams.put", LEADS)).would is WouldAction.NOOP

    # A rollback deletes a team the run created (ADR-078); a second delete does nothing.
    async def test_a_delete_removes_a_team_once(self) -> None:
        hub = Hub()
        await run(hub, "github.teams.put", TeamState(org=ORG, slug="payments"))
        ref = TeamRef(org=ORG, slug="payments")
        assert (await plan(hub, "github.teams.delete", ref)).would is WouldAction.DELETE
        found = await run(hub, "github.teams.delete", ref)
        assert isinstance(found, TeamPresence)
        assert not found.exists
        assert (await plan(hub, "github.teams.delete", ref)).would is WouldAction.NOOP
        assert [m for m, p, _ in hub.sent if p == f"{ORGS}/teams/payments"] == ["DELETE"]

    async def test_an_existing_teams_other_members_are_kept(self) -> None:
        hub = Hub()
        await run(hub, "github.teams.put", TeamState(org=ORG, slug="payments"))
        hub.members["payments"] = {"owner-gh": "maintainer"}
        wanted = TeamState(
            org=ORG, slug="payments", members=(TeamMember(login="dev-gh", role="member"),)
        )
        planned = await plan(hub, "github.teams.put", wanted)
        assert planned.would is WouldAction.UPDATE
        assert [c.path for c in planned.diff or []] == ["members"]
        await run(hub, "github.teams.put", wanted)
        assert hub.members["payments"] == {"owner-gh": "maintainer", "dev-gh": "member"}

    async def test_grants_add_roles_and_keep_others(self) -> None:
        hub = Hub()
        await run(hub, "github.teams.put", TeamState(org=ORG, slug="payments"))
        hub.grants["payments"] = {"old-repo": "pull"}
        grants = TeamRepoGrants(org=ORG, slug="payments",
                                repos=(TeamRepo(name="payments-api", role="write"),))  # fmt: skip
        assert (await plan(hub, "github.teams.grant_repos", grants)).would is WouldAction.UPDATE
        await run(hub, "github.teams.grant_repos", grants)
        assert hub.grants["payments"] == {"old-repo": "pull", "payments-api": "push"}
        assert (await plan(hub, "github.teams.grant_repos", grants)).would is WouldAction.NOOP

    async def test_grants_for_a_team_not_yet_created_wait_for_it(self) -> None:
        grants = TeamRepoGrants(
            org=ORG, slug="payments", repos=(TeamRepo(name="api", role="read"),)
        )
        planned = await plan(Hub(), "github.teams.grant_repos", grants)
        assert (planned.would, planned.preconditions[0].check) == (
            WouldAction.CREATE,
            "team exists",
        )


PLACEHOLDER = PlaceholderRepo(org=ORG, repo="legacy-billing", source_org="contoso-source",
                              source_project="Payments",
                              source_repository="legacy-billing")  # fmt: skip
IMPORT = RepoImport(org=ORG, repo="payments-api", source_org="contoso-source",
                    source_project="Payments", source_repository="payments-api",
                    source_size_bytes=4096)  # fmt: skip


class TestRepos:
    async def test_an_import_into_a_free_name_would_create(self) -> None:
        planned = await plan(Hub(), "bulk.gei.migrate_repo", IMPORT)
        assert planned.would is WouldAction.CREATE

    async def test_an_existing_target_is_a_conflict(self) -> None:
        hub = Hub()
        hub.repos["payments-api"] = {"branches": [{"name": "main"}]}
        planned = await plan(hub, "bulk.gei.migrate_repo", IMPORT)
        found = {"org": ORG, "repo": "payments-api", "exists": True, "empty": False}
        assert (planned.would, planned.current) == (WouldAction.CONFLICT, found)

    @pytest.mark.parametrize(
        ("changes", "check"),
        [({"source_disabled": True}, "source readable"),
         ({"source_size_bytes": 41 * 1024**3}, "source size")],
    )  # fmt: skip
    async def test_a_source_the_importer_cannot_take_is_blocked(
        self, changes: dict[str, Any], check: str
    ) -> None:
        planned = await plan(Hub(), "bulk.gei.migrate_repo", IMPORT.model_copy(update=changes))
        assert (planned.would, planned.preconditions[0].check) == (
            WouldAction.BLOCKED_PRECONDITION, check,
        )  # fmt: skip

    # ADR-070: the default branch and archived, after the import.
    async def test_settings_for_a_repository_still_to_import_wait_for_it(self) -> None:
        settings = RepoSettings(org=ORG, repo="payments-api", default_branch="develop")
        planned = await plan(Hub(), "github.repos.update", settings)
        assert (planned.would, planned.preconditions[0].check) == (
            WouldAction.CREATE, "repository exists",
        )  # fmt: skip

    async def test_a_default_branch_that_differs_is_an_update_and_one_that_matches_is_nothing(
        self,
    ) -> None:
        hub = Hub()
        hub.repos["payments-api"] = {"default_branch": "main"}
        settings = RepoSettings(org=ORG, repo="payments-api", default_branch="develop")
        planned = await plan(hub, "github.repos.update", settings)
        assert planned.would is WouldAction.UPDATE
        assert [(c.path, c.current, c.proposed) for c in planned.diff or []] == [
            ("default_branch", "main", "develop"),
        ]  # fmt: skip
        found = await run(hub, "github.repos.update", settings)
        assert found == RepoSettings(org=ORG, repo="payments-api", default_branch="develop",
                                     archived=False)  # fmt: skip
        assert (await plan(hub, "github.repos.update", settings)).would is WouldAction.NOOP

    async def test_archiving_sends_only_archived(self) -> None:
        hub = Hub()
        hub.repos["legacy-billing"] = {"default_branch": "main"}
        archive = RepoSettings(org=ORG, repo="legacy-billing", archived=True)
        assert settings_body(archive) == {"archived": True}
        found = await run(hub, "github.repos.update", archive)
        assert isinstance(found, RepoSettings)
        assert (found.archived, found.default_branch) == (True, "main")

    # ADR-070: a disabled ADO source becomes a repository whose README names it.
    async def test_a_placeholder_is_created_with_its_readme_once(self) -> None:
        hub = Hub()
        planned = await plan(hub, "github.repos.create_placeholder", PLACEHOLDER)
        assert planned.would is WouldAction.CREATE
        found = await run(hub, "github.repos.create_placeholder", PLACEHOLDER)
        assert isinstance(found, RepoState)
        assert (found.exists, found.empty) == (True, False)
        text = base64.b64decode(hub.repos["legacy-billing"]["readme"]).decode()
        assert "Payments/legacy-billing" in text
        assert "https://dev.azure.com/contoso-source/Payments/_git/legacy-billing" in text
        again = await plan(hub, "github.repos.create_placeholder", PLACEHOLDER)
        assert again.would is WouldAction.NOOP

    async def test_a_placeholder_left_without_its_readme_gets_it(self) -> None:
        hub = Hub()
        hub.repos["legacy-billing"] = {"branches": []}
        planned = await plan(hub, "github.repos.create_placeholder", PLACEHOLDER)
        assert planned.would is WouldAction.UPDATE
        await run(hub, "github.repos.create_placeholder", PLACEHOLDER)
        assert "readme" in hub.repos["legacy-billing"]

    async def test_a_repository_with_other_content_is_a_conflict(self) -> None:
        hub = Hub()
        hub.repos["legacy-billing"] = {"branches": [{"name": "main"}]}
        planned = await plan(hub, "github.repos.create_placeholder", PLACEHOLDER)
        assert planned.would is WouldAction.CONFLICT

    async def test_a_delete_removes_an_existing_repository_once(self) -> None:
        hub = Hub()
        hub.repos["common-lib"] = {}
        ref = RepoRef(org=ORG, repo="common-lib")
        assert (await plan(hub, "github.repos.delete", ref)).would is WouldAction.DELETE
        await run(hub, "github.repos.delete", ref)
        assert (await plan(hub, "github.repos.delete", ref)).would is WouldAction.NOOP

    async def test_property_values_wait_for_the_import_then_set_only_those_named(self) -> None:
        hub = Hub()
        values = RepoProperties(org=ORG, repo="api", properties={"ado_project": "Payments"})
        assert (await plan(hub, "github.repos.set_properties", values)).preconditions
        hub.repos["api"] = {"properties": {"team": "x"}}
        assert (await plan(hub, "github.repos.set_properties", values)).would is WouldAction.UPDATE
        await run(hub, "github.repos.set_properties", values)
        assert hub.repos["api"]["properties"] == {"team": "x", "ado_project": "Payments"}
        assert (await plan(hub, "github.repos.set_properties", values)).would is WouldAction.NOOP


RULESET = RulesetState(org=ORG, scope="api", name="[urmp] main", target="branch",
                       enforcement="active", bypass_teams=("payments",),
                       conditions={"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
                       rules=({"type": "non_fast_forward"},))  # type: ignore[arg-type]  # fmt: skip


class TestRulesets:
    async def test_a_ruleset_waits_for_its_repository_and_bypass_teams(self) -> None:
        planned = await plan(Hub(), "github.rulesets.put", RULESET)
        assert planned.would is WouldAction.CREATE
        assert sorted(p.check for p in planned.preconditions) == [
            "bypass team exists", "repository exists",
        ]  # fmt: skip

    async def test_a_ruleset_is_created_with_team_ids_then_found_unchanged(self) -> None:
        hub = Hub()
        hub.repos["api"] = {}
        await run(hub, "github.teams.put", TeamState(org=ORG, slug="payments"))
        assert (await plan(hub, "github.rulesets.put", RULESET)).would is WouldAction.CREATE
        found = await run(hub, "github.rulesets.put", RULESET)
        assert isinstance(found, RulesetState)
        assert found.bypass_teams == ("payments",)
        posted = [b for m, p, b in hub.sent if p.endswith("/rulesets")][-1]
        assert posted["bypass_actors"] == [
            {"actor_id": 1, "actor_type": "Team", "bypass_mode": "always"}
        ]
        assert (await plan(hub, "github.rulesets.put", RULESET)).would is WouldAction.NOOP

    # ADR-072: the read-back gives the mode back, so the same ruleset is found unchanged.
    async def test_a_pull_request_bypass_is_found_unchanged_after_its_write(self) -> None:
        hub = Hub()
        hub.repos["api"] = {}
        await run(hub, "github.teams.put", TeamState(org=ORG, slug="payments"))
        on_merge = RULESET.model_copy(update={"pull_request_bypass": ("payments",)})
        found = await run(hub, "github.rulesets.put", on_merge)
        assert isinstance(found, RulesetState)
        assert found.pull_request_bypass == ("payments",)
        assert (await plan(hub, "github.rulesets.put", on_merge)).would is WouldAction.NOOP
        assert (await plan(hub, "github.rulesets.put", RULESET)).would is WouldAction.UPDATE

    async def test_a_ruleset_delete_removes_it_once(self) -> None:
        hub = Hub()
        hub.repos["api"] = {}
        hub.rulesets["api"] = {100: {"id": 100, "name": "[urmp] main"}}
        ref = RulesetRef(org=ORG, scope="api", name="[urmp] main")
        assert (await plan(hub, "github.rulesets.delete", ref)).would is WouldAction.DELETE
        await run(hub, "github.rulesets.delete", ref)
        assert (await plan(hub, "github.rulesets.delete", ref)).would is WouldAction.NOOP


class TestInvitations:
    async def test_an_address_is_invited_once_and_named_by_its_hash(self) -> None:
        hub = Hub()
        ask = InviteRequest(org=ORG, email="new.person@example.invalid")
        assert (await plan(hub, "github.orgs.invite", ask)).would is WouldAction.CREATE
        found = await run(hub, "github.orgs.invite", ask)
        assert "example.invalid" not in found.model_dump_json()
        assert (await plan(hub, "github.orgs.invite", ask)).would is WouldAction.NOOP

    # Doc 10, 12.3 (ADR-069): an invitation names its teams; GitHub adds the person on
    # acceptance. A team the plan creates first is waited for, then sent by its id.
    async def test_an_invitation_names_its_teams_by_id_once_they_exist(self) -> None:
        hub = Hub()
        ask = InviteRequest(org=ORG, email="new.person@example.invalid", teams=("payments",))
        planned = await plan(hub, "github.orgs.invite", ask)
        assert [(p.check, p.status) for p in planned.preconditions] == [("team exists", "pending")]
        await run(hub, "github.teams.put", TeamState(org=ORG, slug="payments"))
        await run(hub, "github.orgs.invite", ask)
        posted = [b for m, p, b in hub.sent if m == "POST" and p == f"{ORGS}/invitations"][-1]
        shown = REGISTRY.tools["github.orgs.invite"].request_body
        assert shown is not None
        assert shown(ask)["team_ids"] == ["ref://team/payments"]
        assert posted == {**shown(ask), "team_ids": [hub.teams["payments"]["id"]]}

    async def test_an_invitation_to_a_missing_team_is_not_sent(self) -> None:
        hub = Hub()
        ask = InviteRequest(org=ORG, email="new.person@example.invalid", teams=("payments",))
        with pytest.raises(GatewayError) as raised:
            await run(hub, "github.orgs.invite", ask)
        assert raised.value.code is ToolErrorCode.PRECONDITION_FAILED
        assert not [p for m, p, _ in hub.sent if p == f"{ORGS}/invitations"]

    # A rollback cancels a pending invitation the run sent (ADR-078); a second cancel does nothing.
    async def test_a_cancel_withdraws_a_pending_invitation_once(self) -> None:
        hub = Hub()
        ask = InviteRequest(org=ORG, email="new.person@example.invalid")
        await run(hub, "github.orgs.invite", ask)
        ref = InvitationRef(org=ORG, invitee=ask.invitee)
        assert (await plan(hub, "github.orgs.cancel_invitation", ref)).would is WouldAction.DELETE
        found = await run(hub, "github.orgs.cancel_invitation", ref)
        assert isinstance(found, InvitationPending)
        assert not found.pending
        assert (await plan(hub, "github.orgs.cancel_invitation", ref)).would is WouldAction.NOOP

    async def test_a_member_needs_no_invitation(self) -> None:
        hub = Hub()
        hub.org_members.add("dev-gh")
        planned = await plan(hub, "github.orgs.invite", InviteRequest(org=ORG, login="dev-gh"))
        assert planned.would is WouldAction.NOOP


# Doc 10, 12.3 (ADR-069): organization issue types by name. GitHub's defaults are kept with their
# own description; a put creates a type or sets its color and whether it is enabled.
class TestIssueTypes:
    async def test_a_new_type_is_created_then_found_unchanged(self) -> None:
        hub = Hub()
        incident = IssueTypeState(org=ORG, name="Incident", color="red")
        assert (await plan(hub, "github.issue_types.put", incident)).would is WouldAction.CREATE
        found = await run(hub, "github.issue_types.put", incident)
        assert found == incident
        posted = [b for m, p, b in hub.sent if m == "POST" and p == f"{ORGS}/issue-types"][-1]
        assert posted == {"name": "Incident", "is_enabled": True, "color": "red"}
        assert (await plan(hub, "github.issue_types.put", incident)).would is WouldAction.NOOP

    async def test_a_default_type_keeps_its_description_when_its_color_changes(self) -> None:
        hub = Hub()
        bug = IssueTypeState(org=ORG, name="Bug", color="orange")
        planned = await plan(hub, "github.issue_types.put", bug)
        assert (planned.would, [c.path for c in planned.diff or []]) == (
            WouldAction.UPDATE, ["color"],
        )  # fmt: skip
        await run(hub, "github.issue_types.put", bug)
        (stored,) = [t for t in hub.issue_types if t["name"] == "Bug"]
        assert (stored["color"], stored["description"]) == ("orange", "d")

    async def test_a_type_without_a_color_sends_none(self) -> None:
        hub = Hub()
        await run(hub, "github.issue_types.put", IssueTypeState(org=ORG, name="Risk"))
        posted = [b for m, p, b in hub.sent if m == "POST" and p == f"{ORGS}/issue-types"][-1]
        assert posted == {"name": "Risk", "is_enabled": True}

    async def test_the_organizations_types_are_listed_by_name(self) -> None:
        listed = await run(hub := Hub(), "github.issue_types.list", OrgNameArgs(org=ORG))
        assert isinstance(listed, TargetIssueTypes)
        assert [t.name for t in listed.items] == ["Bug", "Feature", "Task"]
        assert hub.sent == []


# Doc 10, 12.1 (ADR-067): what a plan approves is what execution sends. Every tool a target skill
# runs to create or change something shows its request from its arguments alone, and its dry run
# hashes exactly that request, so the gateway can check it at execution.
def test_every_tool_a_target_skill_runs_shows_its_request() -> None:
    pack = load_skill_pack(SKILLS_DIR)
    run_by_skills = {
        tool
        for skill in pack.skills.values()
        if (ops := skill.front_matter.operations) is not None
        for kind, tool in ops.tools.items()
        if kind != "delete"
    }
    assert run_by_skills
    blind = sorted(t for t in run_by_skills if REGISTRY.tools[t].request_body is None)
    assert blind == []


GRANTS = TeamRepoGrants(org=ORG, slug="payments", repos=(TeamRepo(name="api", role="read"),))
VALUES = RepoProperties(org=ORG, repo="api", properties={"ado_project": "Payments"})


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("github.teams.put", LEADS),
        ("github.teams.grant_repos", GRANTS),
        ("bulk.gei.migrate_repo", IMPORT),
        ("github.repos.set_properties", VALUES),
        ("github.repos.create_placeholder", PLACEHOLDER),
        ("github.repos.update", RepoSettings(org=ORG, repo="api", default_branch="develop")),
        ("github.rulesets.put", RULESET),
        ("github.issue_types.put", IssueTypeState(org=ORG, name="Incident", color="red")),
        ("github.orgs.invite", InviteRequest(org=ORG, login="dev-gh")),
        ("github.orgs.invite", InviteRequest(org=ORG, email="new.person@example.invalid")),
        ("github.orgs.invite", InviteRequest(org=ORG, login="dev-gh", teams=("a", "b"))),
    ],
)
async def test_the_dry_run_hashes_the_request_the_tool_shows(
    tool: str, args: ContractModel
) -> None:
    planned = await plan(Hub(), tool, args)
    shown = REGISTRY.tools[tool].request_body
    assert planned.request_preview is not None
    assert shown is not None
    assert planned.request_preview.body_hash == request_body_hash(shown(args))


async def test_an_invite_by_login_sends_the_looked_up_id_where_the_plan_named_it() -> None:
    hub = Hub()
    ask = InviteRequest(org=ORG, login="dev-gh")
    with pytest.raises(GatewayError):
        await run(hub, "github.orgs.invite", ask)  # the fake keeps no login to read back
    posted = [b for m, p, b in hub.sent if m == "POST" and p == f"{ORGS}/invitations"][-1]
    shown = REGISTRY.tools["github.orgs.invite"].request_body
    assert shown is not None
    assert shown(ask)["invitee_id"] == "ref://user/dev-gh"
    assert posted == {**shown(ask), "invitee_id": 77}


async def test_a_ruleset_sends_its_shown_request_with_team_ids_filled_in() -> None:
    hub = Hub()
    hub.repos["api"] = {}
    await run(hub, "github.teams.put", TeamState(org=ORG, slug="payments"))
    await run(hub, "github.rulesets.put", RULESET)
    posted = [b for m, p, b in hub.sent if p.endswith("/rulesets")][-1]
    shown = REGISTRY.tools["github.rulesets.put"].request_body
    assert shown is not None
    actors = [{**a, "actor_id": 1} for a in shown(RULESET)["bypass_actors"]]  # type: ignore[union-attr, dict-item]
    assert posted == {**shown(RULESET), "bypass_actors": actors}


# Doc 10, 12.3 L5 (ADR-072): a team that may bypass only when merging a pull request is sent so.
def test_a_pull_request_bypass_is_sent_with_its_mode() -> None:
    state = RULESET.model_copy(update={"bypass_teams": ("payments-leads", "platform-admins"),
                                       "pull_request_bypass": ("payments-leads",)})  # fmt: skip
    actors = ruleset_body(state)["bypass_actors"]
    assert isinstance(actors, list)
    assert [(a["bypass_mode"]) for a in actors if isinstance(a, dict)] == ["pull_request", "always"]
