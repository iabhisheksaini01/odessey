from collections import defaultdict
from typing import Any

import httpx
import pytest
from ado_replay import FIXTURES_DIR, AdoReplay, Route, call, fixture, replayed
from urmp_contracts.envelopes import ToolErrorCode
from urmp_contracts.tools.ado import (
    Member,
    PipelinesResources,
    ProjectMemberships,
    RepositoryResource,
    Submodule,
    Submodules,
    WorkItemCount,
)
from urmp_gateway.errors import GatewayError
from urmp_gateway.toolboxes.ado.git import parse_gitmodules, without_credentials
from urmp_gateway.toolboxes.ado.pipelines import MAX_YAML_CHARS, repository_resources

# The topology evidence tools (doc 10, 6.2; ADR-041), replayed from the seeded org's four
# projects as scripts/record_ado_fixtures.py --topology recorded them.
pytestmark = pytest.mark.unit

TOPOLOGY = FIXTURES_DIR / "topology"
VSSPS = "vssps.dev.azure.com"
ANALYTICS = "analytics.dev.azure.com"


# Every recording of one project, by request path. Two pipelines on one repository read the same
# file, so a path can hold more than one recording.
def project(slug: str, **replaced: Route) -> dict[str, Route]:
    routes: dict[str, list[str]] = defaultdict(list)
    for path in sorted((TOPOLOGY / slug).glob("*.json")):
        name = f"topology/{slug}/{path.stem}"
        routes[fixture(name)["request"]["path"]].append(name)
    found: dict[str, Route] = {p: list(names) for p, names in routes.items()}
    for name, reply in replaced.items():
        found[fixture(f"topology/{slug}/{name}")["request"]["path"]] = reply
    return found


def not_found(type_key: str = "GitItemNotFoundException") -> httpx.Response:
    return httpx.Response(404, json={"typeKey": type_key, "message": "not found"})


def body(slug: str, name: str) -> Any:
    return fixture(f"topology/{slug}/{name}")["body"]


async def fails(replay: AdoReplay, tool: str, **args: Any) -> GatewayError:
    with pytest.raises(GatewayError) as caught:
        await call(replay, tool, **args)
    return caught.value


class TestMemberships:
    async def test_lists_every_group_of_the_project_with_its_direct_members(self) -> None:
        out = await call(
            AdoReplay(project("platform")), "ado.graph.list_memberships", project="Platform"
        )
        assert isinstance(out, ProjectMemberships)
        assert len(out.items) == len(body("platform", "graph_groups")["value"])
        assert all(g.principal_name.startswith("[Platform]\\") for g in out.items)
        contributors = next(g for g in out.items if g.principal_name.endswith("\\Contributors"))
        recorded = body("platform", "memberships.contributors")["value"]
        assert [m.descriptor for m in contributors.members] == [
            r["memberDescriptor"] for r in recorded
        ]
        assert {m.kind for m in contributors.members} == {"user", "group"}

    async def test_the_project_is_read_from_core_and_its_groups_from_the_graph_host(self) -> None:
        replay = AdoReplay(project("platform"))
        await call(replay, "ado.graph.list_memberships", project="Platform")
        hosts = [r.url.host for r in replay.requests]
        assert hosts[0] == "dev.azure.com"
        assert set(hosts[1:]) == {VSSPS}
        assert (
            replay.requests[2].url.params["scopeDescriptor"]
            == (body("platform", "graph_descriptor")["value"])
        )

    async def test_a_member_of_a_subject_type_not_listed_is_other(self) -> None:
        unknown = {"value": [{"memberDescriptor": "zzz.Q29udG9zbw", "containerDescriptor": "x"}]}
        routes = project(
            "platform",
            **{"memberships.readers": replayed("topology/platform/memberships.readers", unknown)},
        )
        out = await call(AdoReplay(routes), "ado.graph.list_memberships", project="Platform")
        assert isinstance(out, ProjectMemberships)
        readers = next(g for g in out.items if g.principal_name.endswith("\\Readers"))
        assert readers.members == (Member(descriptor="zzz.Q29udG9zbw", kind="other"),)

    async def test_a_project_the_org_does_not_have_is_not_found(self) -> None:
        replay = AdoReplay(project("platform", get_project=not_found("ProjectDoesNotExist")))
        error = await fails(replay, "ado.graph.list_memberships", project="Platform")
        assert error.code is ToolErrorCode.NOT_FOUND


class TestPipelineResources:
    async def test_yaml_pipelines_list_the_repositories_their_yaml_declares(self) -> None:
        out = await call(
            AdoReplay(project("checkout")), "ado.pipelines.list_resources", project="Checkout"
        )
        assert isinstance(out, PipelinesResources)
        assert [p.name for p in out.items] == ["cart-service-ci", "checkout-web-ci"]
        templates = RepositoryResource(
            alias="templates",
            type="git",
            name="Platform/pipeline-templates",
            ref=None,
            endpoint=None,
            project="Platform",
            repository="pipeline-templates",
        )
        assert all(p.repositories == (templates,) and p.problem is None for p in out.items)
        assert {p.yaml_path for p in out.items} == {"azure-pipelines.yml"}

    async def test_the_yaml_is_read_on_the_pipeline_default_branch(self) -> None:
        replay = AdoReplay(project("checkout"))
        await call(replay, "ado.pipelines.list_resources", project="Checkout")
        items = [r for r in replay.requests if r.url.path.endswith("/items")]
        assert {r.url.params["versionDescriptor.version"] for r in items} == {"main"}
        assert {r.url.params["path"] for r in items} == {"/azure-pipelines.yml"}

    async def test_a_project_without_pipelines_lists_none(self) -> None:
        out = await call(
            AdoReplay(project("test1")), "ado.pipelines.list_resources", project="test1"
        )
        assert out == PipelinesResources(items=())

    async def test_a_classic_pipeline_has_no_yaml_and_reads_no_file(self) -> None:
        definitions = body("checkout", "build_definitions")
        classic = {**definitions["value"][0], "process": {"type": 1}}
        reply = replayed("topology/checkout/build_definitions", {"count": 1, "value": [classic]})
        replay = AdoReplay(project("checkout", build_definitions=reply))
        out = await call(replay, "ado.pipelines.list_resources", project="Checkout")
        assert isinstance(out, PipelinesResources)
        (only,) = out.items
        assert (only.yaml_path, only.repositories, only.problem) == (None, (), None)
        assert len(replay.requests) == 1

    async def test_a_yaml_in_another_kind_of_repository_is_reported_not_read(self) -> None:
        definitions = body("checkout", "build_definitions")
        github = {
            **definitions["value"][0],
            "repository": {"id": "o/r", "type": "GitHub", "name": "o/r"},
        }
        reply = replayed("topology/checkout/build_definitions", {"count": 1, "value": [github]})
        replay = AdoReplay(project("checkout", build_definitions=reply))
        out = await call(replay, "ado.pipelines.list_resources", project="Checkout")
        assert isinstance(out, PipelinesResources)
        assert out.items[0].problem == (
            "the YAML is in a GitHub repository, which the gateway does not read"
        )

    async def test_a_yaml_file_missing_from_its_branch_is_reported(self) -> None:
        routes = project("checkout", **{"pipeline_yaml.cart-service-ci": not_found()})
        out = await call(AdoReplay(routes), "ado.pipelines.list_resources", project="Checkout")
        assert isinstance(out, PipelinesResources)
        problems = {p.name: p.problem for p in out.items}
        assert problems["cart-service-ci"] == (
            "the YAML file was not found on the pipeline's default branch"
        )
        assert problems["checkout-web-ci"] is None

    async def test_a_provider_failure_on_a_yaml_file_fails_the_call(self) -> None:
        routes = project("checkout", **{"pipeline_yaml.cart-service-ci": httpx.Response(503)})
        error = await fails(AdoReplay(routes), "ado.pipelines.list_resources", project="Checkout")
        assert error.code is ToolErrorCode.PROVIDER_5XX


class TestRepositoryResources:
    def test_a_yaml_without_resources_declares_none(self) -> None:
        assert repository_resources("steps:\n  - script: echo\n", "Checkout") == ((), None)

    def test_an_empty_yaml_declares_none(self) -> None:
        assert repository_resources("", "Checkout") == ((), None)

    def test_resources_without_repositories_declare_none(self) -> None:
        assert repository_resources("resources:\n  pipelines: []\n", "Checkout") == ((), None)

    def test_ref_and_endpoint_are_kept(self) -> None:
        text = (
            "resources:\n  repositories:\n    - repository: gh\n      type: github\n"
            "      name: contoso/tools\n      ref: refs/tags/v1\n      endpoint: gh-conn\n"
        )
        found, problem = repository_resources(text, "Checkout")
        assert found == (
            RepositoryResource(
                alias="gh",
                type="github",
                name="contoso/tools",
                ref="refs/tags/v1",
                endpoint="gh-conn",
                project=None,
                repository=None,
            ),
        )
        assert problem is None

    @pytest.mark.parametrize(
        ("name", "named"),
        [
            ("Platform/pipeline-templates", ("Platform", "pipeline-templates")),
            ("pipeline-templates", ("Checkout", "pipeline-templates")),
            ("a/b/c", (None, None)),
        ],
    )
    def test_a_git_resource_names_its_project_and_repository(
        self, name: str, named: tuple[str | None, str | None]
    ) -> None:
        text = (
            "resources:\n  repositories:\n    - repository: t\n      type: git\n"
            f"      name: {name}\n"
        )
        (found,), _ = repository_resources(text, "Checkout")
        assert (found.project, found.repository) == named

    def test_a_yaml_that_does_not_parse_is_a_problem(self) -> None:
        assert repository_resources("resources: [\n", "Checkout") == ((), "the YAML does not parse")

    def test_a_yaml_that_is_not_a_mapping_is_a_problem(self) -> None:
        assert repository_resources("- a\n- b\n", "Checkout") == ((), "the YAML is not a mapping")

    def test_repositories_that_are_not_a_list_are_a_problem(self) -> None:
        text = "resources:\n  repositories: templates\n"
        assert repository_resources(text, "Checkout") == (
            (),
            "resources.repositories is not a list",
        )

    def test_entries_without_a_name_are_counted_and_the_others_kept(self) -> None:
        text = (
            "resources:\n  repositories:\n    - repository: a\n      type: git\n      name: P/a\n"
            "    - repository: b\n      type: git\n    - just text\n"
        )
        found, problem = repository_resources(text, "Checkout")
        assert [e.alias for e in found] == ["a"]
        assert problem == "2 resources.repositories entries lack a repository, type or name"

    def test_a_yaml_past_the_size_limit_is_not_parsed(self) -> None:
        found, problem = repository_resources("#" * (MAX_YAML_CHARS + 1), "Checkout")
        assert (found, problem) == ((), f"the YAML is larger than {MAX_YAML_CHARS} characters")


class TestSubmodules:
    async def test_a_submodule_names_the_repository_its_url_points_at(self) -> None:
        out = await call(
            AdoReplay(project("checkout")),
            "ado.git.list_submodules",
            project="Checkout",
            repository="checkout-web",
        )
        assert out == Submodules(
            items=(
                Submodule(
                    name="libs/common-lib",
                    path="libs/common-lib",
                    url="https://dev.azure.com/contoso-source/Platform/_git/common-lib",
                    organization="contoso-source",
                    project="Platform",
                    repository="common-lib",
                ),
            )
        )

    async def test_a_repository_without_gitmodules_has_no_submodules(self) -> None:
        replay = AdoReplay(project("payments"))
        out = await call(
            replay, "ado.git.list_submodules", project="Payments", repository="payments-api"
        )
        assert out == Submodules(items=())
        assert replay.requests[-1].url.path.endswith("/_apis/git/repositories")

    async def test_an_empty_repository_has_no_submodules(self) -> None:
        out = await call(
            AdoReplay(project("test1")),
            "ado.git.list_submodules",
            project="test1",
            repository="test1",
        )
        assert out == Submodules(items=())

    async def test_a_disabled_repository_is_unreadable(self) -> None:
        replay = AdoReplay(project("payments"))
        error = await fails(
            replay, "ado.git.list_submodules", project="Payments", repository="legacy-billing"
        )
        assert error.code is ToolErrorCode.UNREADABLE

    async def test_a_repository_the_project_does_not_have_is_not_found(self) -> None:
        routes = project("payments")
        routes["/Payments/_apis/git/repositories/no-such-repo/items"] = not_found(
            "GitRepositoryNotFoundException"
        )
        error = await fails(
            AdoReplay(routes),
            "ado.git.list_submodules",
            project="Payments",
            repository="no-such-repo",
        )
        assert error.code is ToolErrorCode.NOT_FOUND


class TestGitmodules:
    def test_entries_are_read_with_quotes_and_comments_skipped(self) -> None:
        text = (
            '# shared code\n[submodule "a"]\n\tpath = libs/a\n\turl = "../a"\n'
            '; another\n[submodule "b"]\n    path=vendor/b\n    url = https://x.example/b.git\n'
        )
        assert parse_gitmodules(text) == [
            {"name": "a", "path": "libs/a", "url": "../a"},
            {"name": "b", "path": "vendor/b", "url": "https://x.example/b.git"},
        ]

    def test_an_entry_without_a_path_or_url_is_skipped_as_git_skips_it(self) -> None:
        text = '[submodule "a"]\n\turl = ../a\n[submodule "b"]\n\tpath = b\n'
        assert parse_gitmodules(text) == []

    def test_keys_of_other_sections_are_not_taken(self) -> None:
        text = '[submodule "a"]\n\tpath = a\n\turl = ../a\n[core]\n\turl = ../evil\n'
        assert parse_gitmodules(text) == [{"name": "a", "path": "a", "url": "../a"}]


class TestSubmoduleUrls:
    def test_credentials_never_leave_the_gateway(self) -> None:
        url = "https://build:s3cr3t@dev.azure.com/contoso-source/Platform/_git/common-lib"
        assert (
            without_credentials(url)
            == "https://dev.azure.com/contoso-source/Platform/_git/common-lib"
        )

    def test_an_ssh_url_is_kept_as_written(self) -> None:
        url = "git@ssh.dev.azure.com:v3/contoso-source/Platform/common-lib"
        assert without_credentials(url) == url

    @pytest.mark.parametrize(
        ("url", "named"),
        [
            ("https://contoso-source.visualstudio.com/Platform/_git/common-lib", "Platform"),
            (
                "https://contoso-source.visualstudio.com/DefaultCollection/Platform/_git/common-lib",
                "Platform",
            ),
            ("git@ssh.dev.azure.com:v3/contoso-source/Platform/common-lib", "Platform"),
            (
                "contoso-source@vs-ssh.visualstudio.com:v3/contoso-source/Platform/common-lib",
                "Platform",
            ),
            ("../common-lib", "Checkout"),
        ],
    )
    async def test_azure_repos_urls_name_their_project(self, url: str, named: str) -> None:
        text = f'[submodule "c"]\n\tpath = c\n\turl = {url}\n'
        recorded = body("checkout", "gitmodules.checkout-web")
        reply = replayed("topology/checkout/gitmodules.checkout-web", {**recorded, "content": text})
        routes = project("checkout", **{"gitmodules.checkout-web": reply})
        out = await call(
            AdoReplay(routes),
            "ado.git.list_submodules",
            project="Checkout",
            repository="checkout-web",
        )
        assert isinstance(out, Submodules)
        (only,) = out.items
        assert (only.organization, only.project, only.repository) == (
            "contoso-source",
            named,
            "common-lib",
        )

    async def test_a_url_outside_azure_repos_names_no_repository(self) -> None:
        text = '[submodule "c"]\n\tpath = c\n\turl = https://github.com/contoso/c.git\n'
        recorded = body("checkout", "gitmodules.checkout-web")
        reply = replayed("topology/checkout/gitmodules.checkout-web", {**recorded, "content": text})
        routes = project("checkout", **{"gitmodules.checkout-web": reply})
        out = await call(
            AdoReplay(routes),
            "ado.git.list_submodules",
            project="Checkout",
            repository="checkout-web",
        )
        assert isinstance(out, Submodules)
        assert (out.items[0].organization, out.items[0].project) == (None, None)


class TestWorkItemCount:
    async def test_counts_the_work_items_of_a_project_through_analytics(self) -> None:
        replay = AdoReplay(project("payments"))
        out = await call(replay, "ado.wit.count_work_items", project="Payments")
        assert out == WorkItemCount(count=body("payments", "work_items")["value"][0]["Count"])
        assert replay.requests[0].url.host == ANALYTICS
        assert "api-version" not in replay.requests[0].url.params

    async def test_a_project_without_work_items_counts_zero(self) -> None:
        out = await call(AdoReplay(project("test1")), "ado.wit.count_work_items", project="test1")
        assert out == WorkItemCount(count=0)

    @pytest.mark.parametrize(
        "value", [[{"Count": "36"}], [{"Count": True}], [{}], [{"Count": 1}, {"Count": 2}]]
    )
    async def test_an_aggregate_that_is_not_one_whole_number_is_unreadable(
        self, value: Any
    ) -> None:
        reply = replayed("topology/payments/work_items", {"value": value})
        replay = AdoReplay(project("payments", work_items=reply))
        error = await fails(replay, "ado.wit.count_work_items", project="Payments")
        assert error.code is ToolErrorCode.UNREADABLE
