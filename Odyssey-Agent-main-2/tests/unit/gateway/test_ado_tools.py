import json
from typing import Any

import httpx
import pytest
from ado_replay import SERVICE, AdoReplay, Route, ado_client, call, fixture, replayed, spec
from gateway_fakes import SKILL, caller, gateway, token
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import (
    Role,
    ToolErrorCode,
    UntrustedText,
    WouldAction,
    WouldResult,
    tool_allowlist_hash,
)
from urmp_contracts.tools.ado import (
    CommitAuthors,
    ConnectionData,
    GroupMemberships,
    LfsUsages,
    OrgGitAces,
    OrgRegion,
    PipelineRunHours,
    PolicyConfigurations,
    PolicyType,
    Projects,
    Refs,
    Repositories,
    Repository,
    SessionTokens,
    SourceRepoState,
    TeamAdmins,
    Teams,
    Wikis,
    WorkItemTypes,
)
from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.authz import SkillGrants
from urmp_gateway.pipeline.rates import RATE_LIMITS, check_endpoint_classes
from urmp_gateway.registry import ToolContext, ToolRegistry
from urmp_gateway.toolboxes.ado import ADO_TOOLS
from urmp_gateway.toolboxes.ado.security import (
    decode_ref,
    named_bits,
    subject_key,
    token_level,
)

pytestmark = pytest.mark.unit

REPOS = "/Payments/_apis/git/repositories"


def path_of(name: str) -> str:
    path: str = fixture(name)["request"]["path"]
    return path


def recorded(*names: str) -> dict[str, Route]:
    return {path_of(name): name for name in names}


async def fails(replay: AdoReplay, tool: str, **args: Any) -> GatewayError:
    with pytest.raises(GatewayError) as caught:
        await call(replay, tool, **args)
    return caught.value


def body(name: str) -> Any:
    return fixture(name)["body"]


class TestRegistration:
    def test_the_slice_tools_are_registered(self) -> None:
        assert {s.name for s in ADO_TOOLS} == {
            "ado.core.get_connection_data",
            "ado.core.get_org_region",
            "ado.core.list_projects",
            "ado.git.list_repos",
            "ado.git.list_lfs_usage",
            "ado.git.get_repo_state",
            "ado.git.set_disabled",
            "ado.git.get_repository",
            "ado.git.list_refs",
            "ado.policy.list_configurations",
            "ado.policy.get_type",
            "ado.wiki.list_wikis",
            "ado.git.list_submodules",
            "ado.graph.list_memberships",
            "ado.pipelines.list_resources",
            "ado.wit.count_work_items",
            "ado.core.get_project",
            "ado.core.list_teams",
            "ado.graph.list_groups",
            "ado.graph.list_users",
            "ado.extensions.list_installed",
            "ado.policy.list_reviewers",
            "ado.build.list_definitions",
            "ado.security.list_git_acls",
            "ado.security.list_git_acl_subjects",
            "ado.tokens.list_personal_access_tokens",
            "ado.git.list_commit_authors",
            "ado.graph.list_group_memberships",
            "ado.security.list_git_root_acl",
            "ado.analytics.pipeline_runs",
            "ado.core.list_team_admins",
            "ado.wit.list_work_item_types",
            "ado.core.check_token_scopes",
            "ado.hooks.list_subscriptions",
            "ado.wiki.list_pages",
        }

    # Analytics has its own, heavier budget (doc 10, 2.5).
    def test_all_are_reads_on_the_ado_read_budgets(self) -> None:
        registry = ToolRegistry.from_specs(ADO_TOOLS)
        check_endpoint_classes(registry, RATE_LIMITS)
        # The source is read only, but for the one write a human may choose: enabling a disabled
        # repository for its import, and disabling it again (ADR-070).
        writes = {s.name: (s.role, s.endpoint_class) for s in ADO_TOOLS if s.role is not Role.READ}
        assert writes == {"ado.git.set_disabled": (Role.EXECUTE, "ado.rest.write")}
        reads = [s for s in ADO_TOOLS if s.role is Role.READ]
        analytics = {s.name for s in reads if s.endpoint_class == "ado.analytics"}
        assert analytics == {"ado.wit.count_work_items", "ado.analytics.pipeline_runs"}
        assert {s.endpoint_class for s in reads} == {"ado.rest.read", "ado.analytics"}

    def test_each_tool_is_filed_under_its_domain(self) -> None:
        assert {s.name: s.domain for s in ADO_TOOLS} == {
            "ado.core.get_connection_data": Domain.GOVERNANCE,
            "ado.core.get_org_region": Domain.GOVERNANCE,
            "ado.core.list_projects": Domain.PROJECT,
            "ado.git.list_repos": Domain.CODE,
            "ado.git.list_lfs_usage": Domain.CODE,
            "ado.git.get_repo_state": Domain.CODE,
            "ado.git.set_disabled": Domain.CODE,
            "ado.git.get_repository": Domain.CODE,
            "ado.git.list_refs": Domain.CODE,
            "ado.policy.list_configurations": Domain.CODE,
            "ado.policy.get_type": Domain.CODE,
            "ado.wiki.list_wikis": Domain.KNOWLEDGE,
            "ado.git.list_submodules": Domain.CODE,
            "ado.graph.list_memberships": Domain.IDENTITY,
            "ado.pipelines.list_resources": Domain.CICD,
            "ado.wit.count_work_items": Domain.WORK_TRACKING,
            "ado.core.get_project": Domain.PROJECT,
            "ado.core.list_teams": Domain.PROJECT,
            "ado.graph.list_groups": Domain.IDENTITY,
            "ado.graph.list_users": Domain.IDENTITY,
            "ado.extensions.list_installed": Domain.GOVERNANCE,
            "ado.policy.list_reviewers": Domain.CODE,
            "ado.build.list_definitions": Domain.CICD,
            "ado.security.list_git_acls": Domain.ACCESS,
            "ado.security.list_git_acl_subjects": Domain.ACCESS,
            "ado.tokens.list_personal_access_tokens": Domain.INTEGRATIONS,
            "ado.git.list_commit_authors": Domain.IDENTITY,
            "ado.graph.list_group_memberships": Domain.IDENTITY,
            "ado.security.list_git_root_acl": Domain.ACCESS,
            "ado.analytics.pipeline_runs": Domain.CICD,
            "ado.core.list_team_admins": Domain.PROJECT,
            "ado.wit.list_work_item_types": Domain.WORK_TRACKING,
            "ado.core.check_token_scopes": Domain.GOVERNANCE,
            "ado.hooks.list_subscriptions": Domain.INTEGRATIONS,
            "ado.wiki.list_pages": Domain.KNOWLEDGE,
        }


class TestConnectionData:
    async def test_identifies_the_org_and_the_caller(self) -> None:
        replay = AdoReplay(recorded("connection_data"))
        data = await call(replay, "ado.core.get_connection_data")
        raw = body("connection_data")
        assert isinstance(data, ConnectionData)
        assert str(data.instance_id) == raw["instanceId"]
        assert str(data.authenticated_user_id) == raw["authenticatedUser"]["id"]
        assert data.deployment_type == "hosted"

    async def test_pins_the_preview_version_the_org_needs(self) -> None:
        replay = AdoReplay(recorded("connection_data"))
        await call(replay, "ado.core.get_connection_data")
        assert replay.params() == {"api-version": "7.1-preview"}
        assert fixture("connection_data.unversioned_preview")["status"] == 400


class TestOrgRegion:
    async def test_reads_the_scale_unit_tenant_and_deployment(self) -> None:
        replay = AdoReplay(recorded("connection_data.services"))
        region = await call(replay, "ado.core.get_org_region")
        raw = body("connection_data.services")
        tenant = raw["authenticatedUser"]["descriptor"].split(";")[1].split("\\")[0]
        assert isinstance(region, OrgRegion)
        assert region.scale_unit == "tfsprodcin2"
        assert str(region.tenant_id) == tenant
        assert region.deployment_type == "hosted"

    async def test_asks_for_the_services_on_the_preview_version(self) -> None:
        replay = AdoReplay(recorded("connection_data.services"))
        await call(replay, "ado.core.get_org_region")
        assert replay.params() == {
            "connectOptions": "IncludeServices",
            "api-version": "7.1-preview",
        }

    async def test_no_host_guid_mapping_leaves_the_scale_unit_unknown(self) -> None:
        raw = body("connection_data.services")
        mappings = raw["locationServiceData"]["accessMappings"]
        raw["locationServiceData"]["accessMappings"] = [
            m for m in mappings if m["moniker"] != "HostGuidAccessMapping"
        ]
        replay = AdoReplay({"/_apis/connectionData": replayed("connection_data.services", raw)})
        region = await call(replay, "ado.core.get_org_region")
        assert isinstance(region, OrgRegion)
        assert region.scale_unit is None

    async def test_an_identity_without_a_tenant_leaves_the_tenant_unknown(self) -> None:
        raw = body("connection_data.services")
        raw["authenticatedUser"]["descriptor"] = "Microsoft.TeamFoundation.Identity;S-1-9-1551"
        replay = AdoReplay({"/_apis/connectionData": replayed("connection_data.services", raw)})
        region = await call(replay, "ado.core.get_org_region")
        assert isinstance(region, OrgRegion)
        assert region.tenant_id is None


class TestProjects:
    async def test_lists_every_project(self) -> None:
        replay = AdoReplay(recorded("list_projects"))
        projects = await call(replay, "ado.core.list_projects")
        assert isinstance(projects, Projects)
        assert [p.name for p in projects.items] == ["Payments", "test1", "Checkout", "Platform"]
        assert replay.params() == fixture("list_projects")["request"]["params"]

    async def test_description_is_untrusted_text(self) -> None:
        projects = await call(AdoReplay(recorded("list_projects")), "ado.core.list_projects")
        assert isinstance(projects, Projects)
        payments = projects.items[0]
        assert payments.description == UntrustedText(
            untrusted_text=body("list_projects")["value"][0]["description"],
            origin=f"ado:project/{payments.id}#description",
        )

    async def test_missing_description_is_none(self) -> None:
        projects = await call(AdoReplay(recorded("list_projects")), "ado.core.list_projects")
        assert isinstance(projects, Projects)
        assert projects.items[1].description is None

    async def test_empty_description_is_none(self) -> None:
        project = {**body("list_projects")["value"][0], "description": ""}
        listed = httpx.Response(200, json={"count": 1, "value": [project]})
        projects = await call(AdoReplay({"/_apis/projects": listed}), "ado.core.list_projects")
        assert isinstance(projects, Projects)
        assert projects.items[0].description is None

    async def test_follows_continuation_tokens(self) -> None:
        rest = {"count": 2, "value": body("list_projects")["value"][2:]}
        pages: list[str | httpx.Response] = ["list_projects.page1", httpx.Response(200, json=rest)]
        replay = AdoReplay({"/_apis/projects": pages})
        projects = await call(replay, "ado.core.list_projects")
        assert isinstance(projects, Projects)
        assert len(projects.items) == 4
        assert replay.params(1)["continuationToken"] == "continuation-1"


TEAMS = "/_apis/projects/Payments/teams"


def team(n: int) -> dict[str, Any]:
    return {
        "id": f"00000000-0000-0000-0000-{n:012d}",
        "name": f"team-{n}",
        "description": None,
        "projectId": "11111111-1111-1111-1111-111111111111",
        "projectName": "Payments",
    }


# The teams API pages with $top and $skip (ADR-046); a full page means another may follow.
class TestTeams:
    async def test_every_page_is_read_until_a_short_one(self) -> None:
        first = httpx.Response(200, json={"count": 100, "value": [team(n) for n in range(100)]})
        last = httpx.Response(200, json={"count": 2, "value": [team(100), team(101)]})
        replay = AdoReplay({TEAMS: [first, last]})
        out = await call(replay, "ado.core.list_teams", project="Payments")
        assert isinstance(out, Teams)
        assert len(out.items) == 102
        assert [replay.params(i)["$skip"] for i in range(2)] == ["0", "100"]

    async def test_a_page_with_no_value_array_is_unreadable(self) -> None:
        replay = AdoReplay({TEAMS: httpx.Response(200, json={"count": 0})})
        with pytest.raises(GatewayError) as raised:
            await call(replay, "ado.core.list_teams", project="Payments")
        assert raised.value.code is ToolErrorCode.UNREADABLE


# Doc 10, 12.3 (ADR-069): each team's admins, named as their identity records are; members who
# are not admins are never looked up, and nothing personal leaves the tool.
class TestTeamAdmins:
    def replay(self, members: list[dict[str, Any]] | None = None) -> AdoReplay:
        team_0 = "00000000-0000-0000-0000-000000000000"
        first = [{"identity": {"id": f"i-{n}", "uniqueName": f"user{n}@example.invalid"},
                  "isTeamAdmin": n == 1} for n in range(100)]  # fmt: skip
        identity = {"id": "i-1", "subjectDescriptor": "aad.user-1",
                    "properties": {"Mail": {"$value": "user1@example.invalid"}}}  # fmt: skip
        return AdoReplay({
            TEAMS: httpx.Response(200, json={"value": [team(0)]}),
            f"{TEAMS}/{team_0}/members": [
                httpx.Response(200, json={"value": members if members is not None else first}),
                httpx.Response(200, json={"value": [
                    {"identity": {"id": "i-100"}, "isTeamAdmin": True}]}),
            ],
            "/_apis/identities": httpx.Response(200, json={"value": [
                identity, {"id": "i-100", "subjectDescriptor": "aad.user-100"}]}),
            "/_apis/graph/users/aad.user-1": httpx.Response(200, json=graph_user(1)),
            "/_apis/graph/users/aad.user-100": httpx.Response(200, json=graph_user(100)),
        })  # fmt: skip

    async def test_admins_on_every_page_are_named_by_origin_and_origin_id(self) -> None:
        replay = self.replay()
        out = await call(replay, "ado.core.list_team_admins", project="Payments")
        assert isinstance(out, TeamAdmins)
        rows = [(str(a.team), a.kind, a.scope, a.source_id) for a in out.items]
        team_0 = "00000000-0000-0000-0000-000000000000"
        assert rows == [(team_0, "identity", "aad", "origin-1"),
                        (team_0, "identity", "aad", "origin-100")]  # fmt: skip
        assert {a.key for a in out.items} == {f"{team_0}:i-1", f"{team_0}:i-100"}
        looked_up = [r.url.params["identityIds"] for r in replay.requests
                     if r.url.path.endswith("/_apis/identities")]  # fmt: skip
        assert looked_up == ["i-1,i-100"]
        assert "example.invalid" not in out.model_dump_json()

    # A build or service identity has no record and can never maintain a GitHub team.
    async def test_a_service_identity_admin_is_left_out(self) -> None:
        replay = self.replay()
        replay.routes["/_apis/identities"] = [httpx.Response(200, json={"value": [
            {"id": "i-1", "subjectDescriptor": "svc.build"},
            {"id": "i-100", "subjectDescriptor": "aad.user-100"},
        ]})]  # fmt: skip
        out = await call(replay, "ado.core.list_team_admins", project="Payments")
        assert isinstance(out, TeamAdmins)
        assert [a.source_id for a in out.items] == ["origin-100"]

    async def test_a_team_without_admins_looks_nobody_up(self) -> None:
        replay = self.replay([{"identity": {"id": "i-5"}, "isTeamAdmin": False}])
        out = await call(replay, "ado.core.list_team_admins", project="Payments")
        assert isinstance(out, TeamAdmins)
        assert out.items == ()
        assert not [r for r in replay.requests if r.url.path.endswith("/_apis/identities")]


PROCESS_ID = "adcc42ab-9882-485e-a3ed-7678f01f66bc"
WIT = f"/_apis/work/processes/{PROCESS_ID}/workitemtypes"
WIT_CATEGORIES = "/Payments/_apis/wit/workitemtypecategories"
PROJECT = "/_apis/projects/Payments"


# Doc 10, 12.3 (ADR-069): the work item types of the project's process, with their states; ADO's
# categories say which belong to Test Plans. The process API answers without form layouts.
class TestWorkItemTypes:
    def replay(self) -> AdoReplay:
        def wit(name: str, ref: str) -> dict[str, Any]:
            state = {"name": "New", "color": "b2b2b2", "stateCategory": "Proposed", "order": 1}
            return {"name": name, "referenceName": ref, "color": "CC293D", "icon": "icon_insect",
                    "isDisabled": False, "description": "free text", "customization": "system",
                    "states": [state]}  # fmt: skip

        categories = [
            {"referenceName": "Microsoft.HiddenCategory",
             "workItemTypes": [{"name": "Shared Steps"}]},
            {"referenceName": "Microsoft.TestCaseCategory",
             "workItemTypes": [{"name": "Test Case"}]},
            {"referenceName": "Microsoft.BugCategory", "workItemTypes": [{"name": "Bug"}]},
        ]  # fmt: skip
        project = {"id": "11111111-1111-1111-1111-111111111111", "name": "Payments",
                   "capabilities": {"processTemplate": {"templateTypeId": PROCESS_ID,
                                                        "templateName": "Agile"}}}  # fmt: skip
        return AdoReplay({
            PROJECT: httpx.Response(200, json=project),
            WIT_CATEGORIES: httpx.Response(200, json={"value": categories}),
            WIT: httpx.Response(200, json={"value": [
                wit("Bug", "Microsoft.VSTS.WorkItemTypes.Bug"),
                wit("Test Case", "Microsoft.VSTS.WorkItemTypes.TestCase"),
                wit("Shared Steps", "Microsoft.VSTS.WorkItemTypes.SharedStep"),
            ]}),
        })  # fmt: skip

    async def test_each_type_has_its_category_states_and_no_free_text(self) -> None:
        replay = self.replay()
        out = await call(replay, "ado.wit.list_work_item_types", project="Payments")
        assert isinstance(out, WorkItemTypes)
        assert [(t.name, t.category) for t in out.items] == [
            ("Bug", "standard"), ("Test Case", "test"), ("Shared Steps", "hidden"),
        ]  # fmt: skip
        (state,) = out.items[0].states
        assert (state.name, state.category, state.color) == ("New", "Proposed", "b2b2b2")
        assert out.items[0].icon == "icon_insect"
        assert "free text" not in out.model_dump_json()
        types_request = next(r for r in replay.requests if r.url.path.endswith("/workitemtypes"))
        assert types_request.url.params["$expand"] == "states"

    async def test_a_list_with_no_value_array_is_unreadable(self) -> None:
        replay = self.replay()
        replay.routes[WIT] = [httpx.Response(200, json={"count": 0})]
        failure = await fails(replay, "ado.wit.list_work_item_types", project="Payments")
        assert failure.code is ToolErrorCode.UNREADABLE


# Git ACL tokens and permission bits (ADR-048).
class TestGitSecurity:
    def test_a_branch_token_decodes_its_utf16_hex_segments(self) -> None:
        parts = ["refs", "heads", "720065006c006500610073006500", "31002e003000"]
        assert decode_ref(parts, "t") == "refs/heads/release/1.0"

    def test_a_token_that_is_not_hex_is_unreadable(self) -> None:
        with pytest.raises(GatewayError) as raised:
            decode_ref(["refs", "heads", "zz"], "t")
        assert raised.value.code is ToolErrorCode.UNREADABLE

    def test_bits_are_named_by_the_namespace(self) -> None:
        actions = {2: "GenericRead", 4: "GenericContribute", 16: "CreateBranch"}
        assert named_bits(2 | 16, actions, "t") == {"GenericRead": True, "CreateBranch": True}

    def test_a_bit_the_namespace_does_not_define_is_unreadable(self) -> None:
        with pytest.raises(GatewayError) as raised:
            named_bits(2 | 64, {2: "GenericRead"}, "t")
        assert raised.value.code is ToolErrorCode.UNREADABLE

    @pytest.mark.parametrize(
        ("parts", "level"),
        [([], "project"), (["r-1"], "repository"), (["r-1", "refs", "heads", "6d00"], "branch")],
    )
    def test_a_token_below_the_project_names_its_level(self, parts: list[str], level: str) -> None:
        assert token_level(parts) == level

    def test_subject_keys_ignore_descriptor_case(self) -> None:
        assert subject_key("Microsoft.Identity;S-1") == subject_key("microsoft.identity;s-1")


class TestRepositories:
    async def test_lists_hidden_wiki_and_disabled_repos(self) -> None:
        replay = AdoReplay(recorded("list_repos"))
        repos = await call(replay, "ado.git.list_repos", project="Payments")
        assert isinstance(repos, Repositories)
        by_name = {r.name: r for r in repos.items}
        assert set(by_name) == {
            "payments-api",
            "payments-worker",
            "legacy-billing",
            "Payments.wiki",
        }
        assert by_name["legacy-billing"].is_disabled
        assert replay.params() == {"api-version": "7.1", "includeHidden": "true"}

    async def test_gets_a_repository_by_name(self) -> None:
        replay = AdoReplay(recorded("get_repository"))
        repo = await call(
            replay, "ado.git.get_repository", project="Payments", repository="payments-api"
        )
        assert isinstance(repo, Repository)
        assert (repo.name, repo.project_name, repo.is_disabled) == (
            "payments-api",
            "Payments",
            False,
        )
        assert repo.default_branch == "refs/heads/develop"
        assert replay.params() == {"api-version": "7.1"}

    async def test_disabled_repository_is_found_through_the_list(self) -> None:
        replay = AdoReplay(recorded("get_repository.disabled", "list_repos"))
        repo = await call(
            replay, "ado.git.get_repository", project="Payments", repository="legacy-billing"
        )
        assert isinstance(repo, Repository)
        assert (repo.name, repo.is_disabled) == ("legacy-billing", True)

    async def test_disabled_repository_name_matches_in_any_case(self) -> None:
        routes = {
            **recorded("list_repos"),
            f"{REPOS}/Legacy-Billing": replayed("get_repository.disabled"),
        }
        repo = await call(
            AdoReplay(routes),
            "ado.git.get_repository",
            project="Payments",
            repository="Legacy-Billing",
        )
        assert isinstance(repo, Repository)
        assert repo.name == "legacy-billing"

    async def test_other_errors_are_raised_without_a_lookup(self) -> None:
        replay = AdoReplay({f"{REPOS}/payments-api": httpx.Response(403, json={})})
        error = await fails(
            replay, "ado.git.get_repository", project="Payments", repository="payments-api"
        )
        assert error.code is not ToolErrorCode.NOT_FOUND
        assert len(replay.requests) == 1

    async def test_missing_repository_is_not_found(self) -> None:
        replay = AdoReplay(recorded("get_repository.missing", "list_repos"))
        error = await fails(
            replay, "ado.git.get_repository", project="Payments", repository="no-such-repo"
        )
        assert error.code is ToolErrorCode.NOT_FOUND

    async def test_names_are_percent_encoded_in_the_path(self) -> None:
        empty = httpx.Response(200, json={"count": 0, "value": []})
        replay = AdoReplay({"/Contoso%20Project/_apis/git/repositories": empty})
        repos = await call(replay, "ado.git.list_repos", project="Contoso Project")
        assert repos == Repositories(items=())


class TestRefs:
    async def test_lists_branches_and_tags(self) -> None:
        replay = AdoReplay(recorded("list_refs"))
        refs = await call(
            replay, "ado.git.list_refs", project="Payments", repository="payments-api"
        )
        assert isinstance(refs, Refs)
        names = [r.name for r in refs.items]
        assert len(names) == len(body("list_refs")["value"])
        assert "refs/heads/main" in names
        assert any(n.startswith("refs/tags/") for n in names)
        assert all(r.creator_id is not None for r in refs.items)
        assert replay.params() == {"api-version": "7.1"}

    async def test_creator_is_kept_as_an_id(self) -> None:
        replay = AdoReplay(recorded("list_refs"))
        refs = await call(
            replay, "ado.git.list_refs", project="Payments", repository="payments-api"
        )
        assert isinstance(refs, Refs)
        raw = body("list_refs")["value"][0]
        assert str(refs.items[0].creator_id) == raw["creator"]["id"]

    async def test_lock_and_peeled_tag_target_are_read(self) -> None:
        first, *rest = body("list_refs")["value"]
        peeled = "a" * 40
        locked = {**first, "isLocked": True, "peeledObjectId": peeled}
        listed = httpx.Response(200, json={"count": 1 + len(rest), "value": [locked, *rest]})
        refs = await call(
            AdoReplay({f"{REPOS}/payments-api/refs": listed}),
            "ado.git.list_refs",
            project="Payments",
            repository="payments-api",
        )
        assert isinstance(refs, Refs)
        assert (refs.items[0].is_locked, refs.items[0].peeled_object_id) == (True, peeled)
        assert (refs.items[1].is_locked, refs.items[1].peeled_object_id) == (False, None)

    async def test_disabled_repository_refs_are_unreadable(self) -> None:
        replay = AdoReplay(recorded("list_refs.disabled", "list_repos"))
        error = await fails(
            replay, "ado.git.list_refs", project="Payments", repository="legacy-billing"
        )
        assert error.code is ToolErrorCode.UNREADABLE
        assert "disabled" in error.message

    async def test_enabled_repository_refs_404_stays_not_found(self) -> None:
        routes = {
            **recorded("list_repos"),
            f"{REPOS}/payments-api/refs": replayed("list_refs.disabled"),
        }
        error = await fails(
            AdoReplay(routes), "ado.git.list_refs", project="Payments", repository="payments-api"
        )
        assert error.code is ToolErrorCode.NOT_FOUND

    async def test_other_refs_errors_are_raised_without_a_lookup(self) -> None:
        replay = AdoReplay({f"{REPOS}/payments-api/refs": httpx.Response(403, json={})})
        error = await fails(
            replay, "ado.git.list_refs", project="Payments", repository="payments-api"
        )
        assert error.code is not ToolErrorCode.NOT_FOUND
        assert len(replay.requests) == 1

    async def test_missing_repository_refs_are_not_found(self) -> None:
        routes = {
            **recorded("list_repos"),
            f"{REPOS}/no-such-repo/refs": replayed("get_repository.missing"),
        }
        error = await fails(
            AdoReplay(routes), "ado.git.list_refs", project="Payments", repository="no-such-repo"
        )
        assert error.code is ToolErrorCode.NOT_FOUND


class TestPolicies:
    async def test_lists_every_configuration(self) -> None:
        replay = AdoReplay(recorded("list_policies"))
        policies = await call(replay, "ado.policy.list_configurations", project="Payments")
        assert isinstance(policies, PolicyConfigurations)
        assert len(policies.items) == 11
        assert "Minimum number of reviewers" in {p.type_name for p in policies.items}
        assert replay.params() == {"api-version": "7.1"}

    async def test_settings_are_kept_as_returned(self) -> None:
        policies = await call(
            AdoReplay(recorded("list_policies")),
            "ado.policy.list_configurations",
            project="Payments",
        )
        assert isinstance(policies, PolicyConfigurations)
        raw = {p["id"]: p["settings"] for p in body("list_policies")["value"]}
        for policy in policies.items:
            kept = {k: v for k, v in policy.settings.items() if k != "message"}
            assert kept == {k: v for k, v in raw[policy.id].items() if k != "message"}

    async def test_reviewer_message_is_untrusted_text(self) -> None:
        policies = await call(
            AdoReplay(recorded("list_policies")),
            "ado.policy.list_configurations",
            project="Payments",
        )
        assert isinstance(policies, PolicyConfigurations)
        raw = {p["id"]: p["settings"] for p in body("list_policies")["value"]}
        (with_message,) = [p for p in policies.items if "message" in p.settings]
        assert with_message.settings["message"] == {
            "untrusted_text": raw[with_message.id]["message"],
            "origin": f"ado:policy/{with_message.id}#message",
        }

    async def test_creator_is_kept_as_an_id(self) -> None:
        policies = await call(
            AdoReplay(recorded("list_policies")),
            "ado.policy.list_configurations",
            project="Payments",
        )
        assert isinstance(policies, PolicyConfigurations)
        raw = body("list_policies")["value"][0]
        assert str(policies.items[0].created_by_id) == raw["createdBy"]["id"]

    async def test_settings_that_are_not_an_object_are_unreadable(self) -> None:
        policy = {**body("list_policies")["value"][0], "settings": ["x"]}
        listed = httpx.Response(200, json={"count": 1, "value": [policy]})
        error = await fails(
            AdoReplay({"/Payments/_apis/policy/configurations": listed}),
            "ado.policy.list_configurations",
            project="Payments",
        )
        assert error.code is ToolErrorCode.UNREADABLE

    async def test_gets_a_policy_type(self) -> None:
        replay = AdoReplay(recorded("get_policy_type"))
        type_id = path_of("get_policy_type").rsplit("/", 1)[1]
        policy_type = await call(replay, "ado.policy.get_type", project="Payments", type_id=type_id)
        assert isinstance(policy_type, PolicyType)
        assert policy_type.display_name == body("get_policy_type")["displayName"]

    async def test_missing_policy_type_is_not_found(self) -> None:
        replay = AdoReplay(recorded("get_policy_type.missing"))
        type_id = path_of("get_policy_type.missing").rsplit("/", 1)[1]
        error = await fails(replay, "ado.policy.get_type", project="Payments", type_id=type_id)
        assert error.code is ToolErrorCode.NOT_FOUND


class TestWikis:
    async def test_lists_project_and_code_wikis_with_their_repositories(self) -> None:
        replay = AdoReplay(recorded("list_wikis"))
        wikis = await call(replay, "ado.wiki.list_wikis", project="Payments")
        assert isinstance(wikis, Wikis)
        raw = body("list_wikis")["value"]
        assert [(str(w.repository_id), w.type, w.mapped_path) for w in wikis.items] == [
            (r["repositoryId"], r["type"], r["mappedPath"]) for r in raw
        ]
        assert {w.type for w in wikis.items} == {"projectWiki", "codeWiki"}
        assert replay.params() == {"api-version": "7.1"}

    async def test_project_without_wikis_lists_none(self) -> None:
        replay = AdoReplay(recorded("list_wikis.platform"))
        wikis = await call(replay, "ado.wiki.list_wikis", project="Platform")
        assert isinstance(wikis, Wikis)
        assert wikis.items == ()

    async def test_wiki_without_a_repository_is_unreadable(self) -> None:
        wiki = {**body("list_wikis")["value"][0], "repositoryId": None}
        listed = httpx.Response(200, json={"count": 1, "value": [wiki]})
        error = await fails(
            AdoReplay({path_of("list_wikis"): listed}), "ado.wiki.list_wikis", project="Payments"
        )
        assert error.code is ToolErrorCode.UNREADABLE


class TestUnexpectedShapes:
    async def test_list_without_value_is_unreadable(self) -> None:
        replay = AdoReplay({REPOS: httpx.Response(200, json={"count": 0})})
        error = await fails(replay, "ado.git.list_repos", project="Payments")
        assert error.code is ToolErrorCode.UNREADABLE

    async def test_record_missing_a_field_is_unreadable_and_names_the_field(self) -> None:
        repo = dict(body("list_repos")["value"][0])
        del repo["id"]
        replay = AdoReplay({REPOS: httpx.Response(200, json={"count": 1, "value": [repo]})})
        error = await fails(replay, "ado.git.list_repos", project="Payments")
        assert error.code is ToolErrorCode.UNREADABLE
        assert "id" in error.message
        assert repo["name"] not in error.message

    async def test_list_item_that_is_not_an_object_is_unreadable(self) -> None:
        replay = AdoReplay({REPOS: httpx.Response(200, json={"count": 1, "value": ["x"]})})
        error = await fails(replay, "ado.git.list_repos", project="Payments")
        assert error.code is ToolErrorCode.UNREADABLE

    async def test_retyped_field_is_named_without_echoing_its_value(self) -> None:
        repo = {**body("list_repos")["value"][0], "size": "provider-value-x"}
        replay = AdoReplay({REPOS: httpx.Response(200, json={"count": 1, "value": [repo]})})
        error = await fails(replay, "ado.git.list_repos", project="Payments")
        assert error.code is ToolErrorCode.UNREADABLE
        assert "size" in error.message
        assert "provider-value-x" not in error.message


class TestThroughTheGateway:
    async def test_agent_gets_project_descriptions_withheld(self) -> None:
        tools: dict[str, SkillGrants] = {SKILL: {"ado.core.list_projects": {}}}
        replay = AdoReplay(recorded("list_projects"))
        gw = gateway(specs=ADO_TOOLS, clients={"ado": ado_client(replay)}, skill_tools=tools)
        agent = caller(tool_allowlist_hash=tool_allowlist_hash(tools[SKILL]))
        result = await gw.handle_tool_call(token(agent), "ado.core.list_projects", {})
        assert isinstance(result.data, Projects)
        description = result.data.items[0].description
        assert description is not None
        assert description.untrusted_text is None

    async def test_denied_project_is_out_of_scope(self) -> None:
        gw = gateway(specs=ADO_TOOLS, clients={"ado": ado_client(AdoReplay({}))})
        result = await gw.handle_tool_call(
            token(SERVICE), "ado.git.list_repos", {"project": "test1"}
        )
        assert result.error is not None
        assert result.error.code is ToolErrorCode.SCOPE_DENIED

    async def test_project_id_is_refused(self) -> None:
        project_id = body("list_projects")["value"][1]["id"]
        gw = gateway(specs=ADO_TOOLS, clients={"ado": ado_client(AdoReplay({}))})
        result = await gw.handle_tool_call(
            token(SERVICE), "ado.git.list_repos", {"project": project_id}
        )
        assert result.error is not None
        assert result.error.code is ToolErrorCode.SCHEMA_INVALID


USERS = "/_apis/graph/users"
PATS_OF = "/_apis/tokenadmin/personalaccesstokens/"


def graph_user(n: int) -> dict[str, Any]:
    return {
        "descriptor": f"aad.user-{n}",
        "displayName": f"User {n}",
        "principalName": f"user{n}@example.invalid",
        "origin": "aad",
        "originId": f"origin-{n}",
    }


def session_token(n: int, *, accounts: list[str] | None = None) -> dict[str, Any]:
    return {
        "authorizationId": f"auth-{n}",
        "displayName": f"token {n}",
        "scope": "vso.code vso.build_execute",
        "targetAccounts": accounts,
        "validFrom": "2026-12-01T10:00:00.1234567Z",
        "validTo": "2027-01-05T10:00:00.1234567Z",
        "isValid": True,
        "isPublic": False,
        "token": None,
        "alternateToken": None,
    }


def tokens_page(items: list[dict[str, Any]], more: str | None = None) -> httpx.Response:
    return httpx.Response(200, json={"continuationToken": more, "value": items})


# The token admin API lists one user's tokens at a time and pages in its body (ADR-049).
class TestPersonalAccessTokens:
    async def test_every_users_tokens_are_read_page_by_page(self) -> None:
        replay = AdoReplay(
            {
                USERS: httpx.Response(200, json={"value": [graph_user(1), graph_user(2)]}),
                PATS_OF + "aad.user-1": tokens_page([]),
                PATS_OF + "aad.user-2": [
                    tokens_page([session_token(1, accounts=["acct-1"])], more="next-1"),
                    tokens_page([session_token(2)]),
                ],
            }
        )
        out = await call(replay, "ado.tokens.list_personal_access_tokens")
        assert isinstance(out, SessionTokens)
        assert [t.authorization_id for t in out.items] == ["auth-1", "auth-2"]
        first = out.items[0]
        assert (first.owner_kind, first.owner_scope, first.owner_source_id) == (
            "identity",
            "aad",
            "origin-2",
        )
        assert first.scopes == ("vso.build_execute", "vso.code")
        assert first.target_accounts == ("acct-1",)
        assert out.items[1].target_accounts == ()
        assert str(first.valid_to) == "2027-01-05"
        assert replay.params(3)["continuationToken"] == "next-1"

    async def test_no_secret_field_reaches_the_output(self) -> None:
        leaked = {**session_token(1), "token": "s3cr3t", "alternateToken": "s3cr3t-2"}
        replay = AdoReplay(
            {
                USERS: httpx.Response(200, json={"value": [graph_user(1)]}),
                PATS_OF + "aad.user-1": tokens_page([leaked]),
            }
        )
        out = await call(replay, "ado.tokens.list_personal_access_tokens")
        assert "s3cr3t" not in out.model_dump_json()

    @pytest.mark.parametrize("status", [401, 403])
    async def test_a_refused_read_is_unreadable(self, status: int) -> None:
        replay = AdoReplay(
            {
                USERS: httpx.Response(200, json={"value": [graph_user(1)]}),
                PATS_OF + "aad.user-1": httpx.Response(status, json={}),
            }
        )
        failure = await fails(replay, "ado.tokens.list_personal_access_tokens")
        assert failure.code is ToolErrorCode.UNREADABLE

    async def test_an_empty_continuation_token_ends_the_pages(self) -> None:
        replay = AdoReplay(
            {
                USERS: httpx.Response(200, json={"value": [graph_user(1)]}),
                PATS_OF + "aad.user-1": tokens_page([session_token(1)], more=""),
            }
        )
        out = await call(replay, "ado.tokens.list_personal_access_tokens")
        assert isinstance(out, SessionTokens)
        assert len(out.items) == 1
        assert len(replay.requests) == 2

    async def test_a_continuation_token_seen_before_is_unreadable(self) -> None:
        replay = AdoReplay(
            {
                USERS: httpx.Response(200, json={"value": [graph_user(1)]}),
                PATS_OF + "aad.user-1": tokens_page([session_token(1)], more="again"),
            }
        )
        failure = await fails(replay, "ado.tokens.list_personal_access_tokens")
        assert failure.code is ToolErrorCode.UNREADABLE


REPO_A = "11111111-1111-1111-1111-000000000001"
REPO_B = "11111111-1111-1111-1111-000000000002"


def repo_item(repo_id: str, name: str, *, disabled: bool = False) -> dict[str, Any]:
    return {
        "id": repo_id, "name": name, "isDisabled": disabled, "size": 10,
        "project": {"id": "22222222-2222-2222-2222-222222222222", "name": "Payments"},
        "defaultBranch": "refs/heads/main", "isInMaintenance": False,
        "remoteUrl": "https://example.invalid/r", "sshUrl": "ssh://example.invalid/r",
        "webUrl": "https://example.invalid/r",
    }  # fmt: skip


def commit(n: int, email: str, name: str) -> dict[str, Any]:
    return {"commitId": f"c{n}", "author": {"name": name, "email": email, "date": "2026-12-01"}}


def commits_page(*items: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={"count": len(items), "value": list(items)})


# Commit authors of a project (doc 10, 8.3; ADR-053).
class TestCommitAuthors:
    def replay(self, a_pages: list[httpx.Response]) -> AdoReplay:
        user = {**graph_user(1), "mailAddress": "user1@example.invalid"}
        return AdoReplay(
            {
                USERS: httpx.Response(200, json={"value": [user]}),
                REPOS: httpx.Response(200, json={"value": [
                    repo_item(REPO_A, "repo-a"), repo_item(REPO_B, "repo-b", disabled=True),
                ]}),
                f"{REPOS}/{REPO_A}/commits": a_pages,  # type: ignore[dict-item]
            }
        )  # fmt: skip

    async def test_authors_are_counted_with_their_newest_name_and_account(self) -> None:
        replay = self.replay([commits_page(
            commit(1, "User1@Example.Invalid", "New Name"),
            commit(2, "user1@example.invalid", "Old Name"),
            commit(3, "bot@example.invalid", "Bot"),
        )])  # fmt: skip
        out = await call(replay, "ado.git.list_commit_authors", project="Payments")
        assert isinstance(out, CommitAuthors)
        assert [(a.email, a.name, a.commits, a.account) for a in out.items] == [
            ("bot@example.invalid", "Bot", 1, False),
            ("user1@example.invalid", "New Name", 2, True),
        ]
        assert out.items[0].repositories == ("repo-a",)

    async def test_every_page_is_read_and_a_disabled_repository_is_not(self) -> None:
        full = commits_page(*(commit(n, "a@example.invalid", "A") for n in range(100)))
        replay = self.replay([full, commits_page(commit(100, "a@example.invalid", "A"))])
        out = await call(replay, "ado.git.list_commit_authors", project="Payments")
        assert isinstance(out, CommitAuthors)
        assert out.items[0].commits == 101
        skips = [r.url.params.get("searchCriteria.$skip") for r in replay.requests
                 if r.url.path.endswith("/commits")]  # fmt: skip
        assert skips == ["0", "100"]
        assert not any(REPO_B in r.url.path for r in replay.requests)

    async def test_a_commit_without_an_author_address_is_unreadable(self) -> None:
        replay = self.replay([commits_page({"commitId": "c1", "author": {"name": "A"}})])
        failure = await fails(replay, "ado.git.list_commit_authors", project="Payments")
        assert failure.code is ToolErrorCode.UNREADABLE


PROJECT_ID = "22222222-2222-2222-2222-222222222222"
GROUPS = "/_apis/graph/groups"


def graph_group(descriptor: str, origin_id: str, project: str | None) -> dict[str, Any]:
    domain = (
        f"vstfs:///Classification/TeamProject/{project}"
        if project
        else "vstfs:///Framework/IdentityDomain/x"
    )
    return {"descriptor": descriptor, "originId": origin_id, "domain": domain}


def members_of(*descriptors: str) -> httpx.Response:
    return httpx.Response(200, json={"value": [{"memberDescriptor": d} for d in descriptors]})


# Every group's direct members (doc 10, 8.4; ADR-054).
class TestGroupMemberships:
    def replay(self) -> AdoReplay:
        return AdoReplay({
            GROUPS: httpx.Response(200, json={"value": [
                graph_group("vssgp.contributors", "g-contributors", PROJECT_ID),
                graph_group("vssgp.pca", "g-pca", None),
            ]}),
            "/_apis/graph/memberships/vssgp.contributors": members_of(
                "aad.user-1", "vssgp.leads", "svc.build"),
            "/_apis/graph/memberships/vssgp.pca": members_of("aad.user-1"),
            USERS: httpx.Response(200, json={"value": [
                {"descriptor": "aad.user-1", "origin": "aad", "originId": "o-1"}]}),
            "/_apis/graph/groups/vssgp.leads": httpx.Response(
                200, json=graph_group("vssgp.leads", "g-leads", PROJECT_ID)),
        })  # fmt: skip

    async def test_members_are_named_as_their_records_are(self) -> None:
        out = await call(self.replay(), "ado.graph.list_group_memberships")
        assert isinstance(out, GroupMemberships)
        rows = [(m.group_scope, m.group_source_id, m.member_kind, m.member_scope,
                 m.member_source_id) for m in out.items]  # fmt: skip
        assert rows == [
            (PROJECT_ID, "g-contributors", "group", PROJECT_ID, "g-leads"),
            (PROJECT_ID, "g-contributors", "identity", "aad", "o-1"),
            ("org", "g-pca", "identity", "aad", "o-1"),
        ]
        assert len({m.key for m in out.items}) == 3

    # Members come from the group and user lists already read; only a subject in neither list
    # is looked up, once.
    async def test_members_are_named_from_the_lists_and_looked_up_only_when_missing(self) -> None:
        replay = self.replay()
        await call(replay, "ado.graph.list_group_memberships")
        paths = [r.url.path.split("/_apis/")[1] for r in replay.requests]
        lookups = [p for p in paths if p.startswith(("graph/users/", "graph/groups/"))]
        assert lookups == ["graph/groups/vssgp.leads"]

    async def test_a_pair_is_listed_once_and_services_not_at_all(self) -> None:
        replay = self.replay()
        replay.routes["/_apis/graph/memberships/vssgp.pca"] = [
            members_of("svc.a", "svc.b", "aad.user-1", "aad.user-1")
        ]
        out = await call(replay, "ado.graph.list_group_memberships")
        assert isinstance(out, GroupMemberships)
        pca = [m for m in out.items if m.group_source_id == "g-pca"]
        assert [(m.member_kind, m.member_source_id) for m in pca] == [("identity", "o-1")]


NAMESPACE = "/_apis/securitynamespaces/2e9eb7ed-3c0a-47d4-87c1-0ffdd275fd87"
ROOT_ACL = "/_apis/accesscontrollists/2e9eb7ed-3c0a-47d4-87c1-0ffdd275fd87"


# The namespace root's entries apply to every repository (doc 10, 8.4; ADR-054).
class TestRootAcl:
    def replay(self, root: str = "repoV2") -> AdoReplay:
        actions = [{"bit": 2, "name": "GenericRead"}, {"bit": 16384, "name": "Administer"}]
        entries = {
            "d-pca": {"descriptor": "Microsoft.TeamFoundation.Identity;S-1-pca", "allow": 16386,
                      "deny": 0},
            "d-none": {"descriptor": "Microsoft.TeamFoundation.Identity;S-1-none", "allow": 0,
                       "deny": 0},
        }  # fmt: skip
        # The root names a group by a well-known SID; ADO answers with the group's own descriptor.
        identity = {"id": "i-pca", "descriptor": "Microsoft.TeamFoundation.Identity;S-1-9-own",
                    "subjectDescriptor": "vssgp.pca"}  # fmt: skip
        return AdoReplay({
            NAMESPACE: httpx.Response(200, json={"value": [{"actions": actions}]}),
            ROOT_ACL: httpx.Response(200, json={"value": [
                {"token": root, "inheritPermissions": True, "acesDictionary": entries}]}),
            "/_apis/identities": httpx.Response(200, json={"value": [identity]}),
            "/_apis/graph/groups/vssgp.pca": httpx.Response(
                200, json=graph_group("vssgp.pca", "g-pca", None)),
        })  # fmt: skip

    async def test_root_entries_name_their_subject_and_actions(self) -> None:
        replay = self.replay()
        out = await call(replay, "ado.security.list_git_root_acl")
        assert isinstance(out, OrgGitAces)
        (ace,) = out.items
        assert (ace.subject_kind, ace.subject_scope, ace.subject_source_id) == (
            "group",
            "org",
            "g-pca",
        )
        assert ace.allow == {"GenericRead": True, "Administer": True}
        acl_request = next(r for r in replay.requests if "accesscontrollists" in r.url.path)
        assert (acl_request.url.params["token"], acl_request.url.params["recurse"]) == (
            "repoV2", "false",
        )  # fmt: skip

    async def test_a_token_that_is_not_the_root_is_unreadable(self) -> None:
        failure = await fails(self.replay("repoV2/other"), "ado.security.list_git_root_acl")
        assert failure.code is ToolErrorCode.UNREADABLE


# Pipeline runs per weekday and hour, for the plan's quiet windows (doc 10, 10.2; ADR-058). Only
# counts leave the gateway; the runs themselves do not.
RUNS_PATH = "/Payments/_odata/v4.0-preview/PipelineRuns"


def runs(*started: str | None) -> dict[str, Any]:
    done = "2026-12-03T07:33:10Z"
    return {"value": [{"PipelineRunId": n, "StartedDate": s, "CompletedDate": done}
                      for n, s in enumerate(started, start=1)]}  # fmt: skip


class TestPipelineRuns:
    async def test_runs_are_counted_per_weekday_and_hour_in_utc(self) -> None:
        body = runs("2026-12-03T07:33:10Z", "2026-12-03T07:59:00Z", "2026-12-05T21:00:00+05:30")
        replay = AdoReplay({RUNS_PATH: httpx.Response(200, json=body)})
        found = await call(replay, "ado.analytics.pipeline_runs", project="Payments",
                           since="2026-11-09")  # fmt: skip
        assert isinstance(found, PipelineRunHours)
        assert found.runs == 3
        assert [(h.weekday, h.hour, h.runs) for h in found.hours] == [(3, 7, 2), (5, 15, 1)]

    async def test_the_query_asks_only_for_runs_completed_since_the_date(self) -> None:
        replay = AdoReplay({RUNS_PATH: httpx.Response(200, json=runs())})
        await call(replay, "ado.analytics.pipeline_runs", project="Payments", since="2026-11-09")
        params = dict(replay.requests[0].url.params)
        assert params["$filter"] == "CompletedDate ge 2026-11-09T00:00:00Z"
        assert params["$select"] == "PipelineRunId,StartedDate,CompletedDate"

    async def test_a_run_without_a_start_counts_by_its_completion(self) -> None:
        replay = AdoReplay({RUNS_PATH: httpx.Response(200, json=runs(None))})
        found = await call(replay, "ado.analytics.pipeline_runs", project="Payments",
                           since="2026-11-09")  # fmt: skip
        assert isinstance(found, PipelineRunHours)
        assert [(h.weekday, h.hour) for h in found.hours] == [(3, 7)]


# Doc 10, 12.3 (ADR-070): LFS use from each repository's root .gitattributes; only the answer
# leaves the tool, never the file's text.
class TestLfsUsage:
    ITEMS = "/Payments/_apis/git/repositories/{}/items"
    API = "04b9a626-8c82-5a3d-9f91-0394340cfc36"
    WORKER = "e52f5019-b481-5de7-94db-6ddd47a74128"
    WIKI = "eb1af82f-13e9-56f4-a09d-1416c1c22444"

    @staticmethod
    def attributes(text: str) -> httpx.Response:
        return httpx.Response(200, json={"path": "/.gitattributes", "content": text})

    def replay(self, api: httpx.Response, worker: httpx.Response) -> AdoReplay:
        missing = httpx.Response(404, json={"typeKey": "GitItemNotFoundException"})
        return AdoReplay({
            "/Payments/_apis/git/repositories": "list_repos",
            self.ITEMS.format(self.API): api,
            self.ITEMS.format(self.WORKER): worker,
            self.ITEMS.format(self.WIKI): missing,
        })  # fmt: skip

    async def usage(self, replay: AdoReplay) -> dict[str, bool | None]:
        found = await call(replay, "ado.git.list_lfs_usage", project="Payments")
        assert isinstance(found, LfsUsages)
        return {str(u.repository_id): u.uses_lfs for u in found.items}

    async def test_a_filter_lfs_line_means_lfs_and_a_missing_file_means_none(self) -> None:
        replay = self.replay(
            self.attributes("*.bin filter=lfs diff=lfs merge=lfs -text\n*.onnx filter=lfs\n"),
            self.attributes("* text=auto\n# *.zip filter=lfs\n"),
        )
        found = await self.usage(replay)
        assert (found[self.API], found[self.WORKER], found[self.WIKI]) == (True, False, False)

    async def test_a_disabled_repository_is_unknown_and_not_read(self) -> None:
        replay = self.replay(self.attributes(""), self.attributes(""))
        found = await self.usage(replay)
        assert found["4d1299a3-f845-502f-badc-d0996ba45238"] is None
        assert not any("4d1299a3" in r.url.path for r in replay.requests)

    async def test_the_default_branch_is_read_without_its_refs_prefix(self) -> None:
        replay = self.replay(self.attributes(""), self.attributes(""))
        await self.usage(replay)
        read = next(r for r in replay.requests if self.API in r.url.path)
        assert read.url.params["versionDescriptor.version"] == "develop"
        assert read.url.params["path"] == "/.gitattributes"

    async def test_the_files_text_never_leaves_the_tool(self) -> None:
        replay = self.replay(self.attributes("*.bin filter=lfs # secret-note"),
                             self.attributes(""))  # fmt: skip
        found = await call(replay, "ado.git.list_lfs_usage", project="Payments")
        assert "secret-note" not in found.model_dump_json()


# Doc 10, 12.3 (ADR-070): the one source write, enabling a disabled repository for its import and
# disabling it again; addressed by id, since ADO answers 404 for a disabled repository's name.
class TestSourceRepoState:
    LIST = "/Payments/_apis/git/repositories"
    LEGACY = "4d1299a3-f845-502f-badc-d0996ba45238"

    def listed(self, disabled: bool) -> httpx.Response:
        body = fixture("list_repos")["body"]
        for repo in body["value"]:
            if repo["id"] == self.LEGACY:
                repo["isDisabled"] = disabled
        return httpx.Response(200, json=body)

    async def plan(self, replay: AdoReplay, disabled: bool) -> WouldResult:
        spec_ = spec("ado.git.set_disabled")
        assert spec_.dry_run is not None
        ctx = ToolContext(caller=SERVICE, tool=spec_.name, endpoint_class="ado.rest.read",
                          clients={"ado": ado_client(replay)})  # fmt: skip
        state = SourceRepoState(project="Payments", repository="legacy-billing", disabled=disabled)
        return await spec_.dry_run(ctx, state)

    async def test_enabling_a_disabled_repository_is_an_update_and_disabling_it_is_nothing(
        self,
    ) -> None:
        replay = AdoReplay({self.LIST: self.listed(True)})
        planned = await self.plan(replay, disabled=False)
        assert planned.would is WouldAction.UPDATE
        assert [(c.path, c.current, c.proposed) for c in planned.diff or []] == [
            ("disabled", True, False),
        ]  # fmt: skip
        assert (await self.plan(replay, disabled=True)).would is WouldAction.NOOP

    async def test_the_write_patches_the_repository_by_id_and_reads_it_back(self) -> None:
        replay = AdoReplay({
            self.LIST: [self.listed(True), self.listed(False)],
            f"{self.LIST}/{self.LEGACY}": httpx.Response(200, json={"id": self.LEGACY}),
        })  # fmt: skip
        found = await call(replay, "ado.git.set_disabled", project="Payments",
                           repository="legacy-billing", disabled=False)  # fmt: skip
        assert found == SourceRepoState(project="Payments", repository="legacy-billing",
                                        disabled=False)  # fmt: skip
        (patch,) = [r for r in replay.requests if r.method == "PATCH"]
        assert patch.url.path.endswith(f"/git/repositories/{self.LEGACY}")
        assert json.loads(patch.content) == {"isDisabled": False}

    async def test_a_repository_the_project_does_not_list_is_not_found(self) -> None:
        replay = AdoReplay({self.LIST: self.listed(True)})
        error = await fails(replay, "ado.git.set_disabled", project="Payments",
                            repository="no-such-repo", disabled=False)  # fmt: skip
        assert error.code is ToolErrorCode.NOT_FOUND
