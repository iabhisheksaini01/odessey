from dataclasses import dataclass

from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role
from urmp_contracts.tools.ado import OrgArgs, TokenScopeArea, TokenScopes

from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.ado.base import API_7_1
from urmp_gateway.toolboxes.ado.core import org_scope
from urmp_gateway.toolboxes.ado.extensions import EXTENSIONS_API, EXTMGMT
from urmp_gateway.toolboxes.ado.graph import GRAPH_API, VSSPS
from urmp_gateway.toolboxes.ado.security import GIT_NAMESPACE
from urmp_gateway.toolboxes.ado.wit import ANALYTICS
from urmp_gateway.toolboxes.http import ProviderResponse
from urmp_gateway.toolboxes.records import json_object

# The source token's PAT scopes, checked once before discovery (doc 10, 6.1). A token narrowed
# to some scopes gets 401 from the rest, and the run would read a hollow organization. Each area
# is one cheap request; most ask for a name that does not exist, so a granted scope answers 404
# (or 400) and a missing one answers 401 or 403. Observed on the live org, 2026-12-13.
SCOPE_CHECK = "ado.core.check_token_scopes"
PROBE_NAME = "urmp-scope-probe"
# A descriptor-shaped name: token admin answers a small 400 to it, and a large HTML 404 to
# anything else.
PROBE_DESCRIPTOR = "aad.dXJtcC1zY29wZS1wcm9iZQ"
MISSING = frozenset({401, 403})
ANSWERS = frozenset({400, 401, 403, 404})


@dataclass(frozen=True, slots=True)
class Probe:
    path: str
    host: str | None = None
    params: tuple[tuple[str, str], ...] = tuple(API_7_1.items())
    # "{project}" in the path: the probe runs in the organization's first project.
    in_project: bool = False


@dataclass(frozen=True, slots=True)
class Area:
    area: str
    scope: str
    probe: Probe
    # The read tools that call this area's endpoints.
    tools: tuple[str, ...]


PROJECT = "{project}"
AREAS: tuple[Area, ...] = (
    Area("project", "Project and Team (Read)",
         Probe("/_apis/projects", params=(("$top", "1"), *API_7_1.items())),
         ("ado.core.list_projects", "ado.core.get_project", "ado.core.list_teams",
          "ado.core.list_team_admins", "ado.wit.list_work_item_types",
          "ado.security.list_git_acls", "ado.hooks.list_subscriptions")),
    Area("graph", "Graph (Read)",
         Probe(f"/_apis/graph/descriptors/{PROJECT}", VSSPS, tuple(GRAPH_API.items()), True),
         ("ado.graph.list_users", "ado.graph.list_groups", "ado.graph.list_memberships",
          "ado.graph.list_group_memberships", "ado.git.list_commit_authors",
          "ado.tokens.list_personal_access_tokens", "ado.core.list_team_admins",
          "ado.policy.list_reviewers", "ado.security.list_git_acl_subjects",
          "ado.security.list_git_root_acl")),
    Area("identity", "Identity (Read)",
         Probe("/_apis/identities", VSSPS,
               (("searchFilter", "General"), ("filterValue", PROBE_NAME),
                ("queryMembership", "None"), *API_7_1.items())),
         ("ado.core.list_team_admins", "ado.policy.list_reviewers",
          "ado.security.list_git_acl_subjects", "ado.security.list_git_root_acl")),
    Area("code", "Code (Read)",
         Probe(f"/{PROJECT}/_apis/git/repositories/{PROBE_NAME}", in_project=True),
         ("ado.git.list_repos", "ado.git.list_lfs_usage", "ado.git.get_repository",
          "ado.git.get_repo_state", "ado.git.list_refs", "ado.git.list_submodules",
          "ado.git.list_commit_authors", "ado.policy.list_configurations",
          "ado.policy.get_type", "ado.policy.list_reviewers", "ado.pipelines.list_resources",
          "ado.security.list_git_acls", "ado.hooks.list_subscriptions")),
    Area("build", "Build (Read)",
         Probe(f"/{PROJECT}/_apis/build/definitions", params=(("$top", "1"), *API_7_1.items()),
               in_project=True),
         ("ado.build.list_definitions", "ado.pipelines.list_resources")),
    Area("wiki", "Wiki (Read)",
         Probe(f"/{PROJECT}/_apis/wiki/wikis/{PROBE_NAME}", in_project=True),
         ("ado.wiki.list_wikis", "ado.wiki.list_pages")),
    Area("work", "Work Items (Read)", Probe("/_apis/work/processes"),
         ("ado.wit.list_work_item_types",)),
    Area("analytics", "Analytics (Read)",
         Probe("/_odata/v4.0-preview/Projects", ANALYTICS,
               (("$top", "1"), ("$select", "ProjectName"))),
         ("ado.wit.count_work_items", "ado.analytics.pipeline_runs")),
    Area("extensions", "Extensions (Read)",
         Probe("/_apis/extensionmanagement/installedextensionsbyname/urmp/scope-probe", EXTMGMT,
               tuple(EXTENSIONS_API.items())),
         ("ado.extensions.list_installed",)),
    Area("security", "Security (Manage)",
         Probe(f"/_apis/accesscontrollists/{GIT_NAMESPACE}",
               params=(("token", PROBE_NAME), *API_7_1.items())),
         ("ado.security.list_git_acls", "ado.security.list_git_acl_subjects",
          "ado.security.list_git_root_acl")),
    Area("hooks", "Service Hooks (Read)",
         Probe("/_apis/hooks/subscriptions/6f1d1c3e-7b2a-4d8e-9c41-2a5b0e3f9d17"),
         ("ado.hooks.list_subscriptions",)),
    Area("tokens", "Token Administration (Read)",
         Probe(f"/_apis/tokenadmin/personalaccesstokens/{PROBE_DESCRIPTOR}", VSSPS,
               tuple(GRAPH_API.items())),
         ("ado.tokens.list_personal_access_tokens",)),
)  # fmt: skip


async def _ask(ctx: ToolContext, probe: Probe, project: str | None) -> ProviderResponse | None:
    if probe.in_project and project is None:
        return None
    path = probe.path.replace(PROJECT, project or "")
    return await ctx.ado.request(
        "GET", path, host=probe.host, params=dict(probe.params), read_statuses=ANSWERS
    )


def _first_project(answer: ProviderResponse | None) -> str | None:
    if answer is None or answer.status != 200:
        return None
    value = json_object(answer.json(), "/_apis/projects").get("value")
    first: JsonValue = value[0] if isinstance(value, list) and value else None
    found = first.get("id") if isinstance(first, dict) else None
    return found if isinstance(found, str) else None


def _area(area: Area, answer: ProviderResponse | None) -> TokenScopeArea:
    status = answer.status if answer is not None else None
    return TokenScopeArea(
        area=area.area, scope=area.scope, tools=area.tools, status=status,
        granted=None if status is None else status not in MISSING,
    )  # fmt: skip


async def check_token_scopes_fn(ctx: ToolContext, args: OrgArgs) -> TokenScopes:
    answers: dict[str, ProviderResponse | None] = {}
    project = None
    for area in AREAS:
        answers[area.area] = await _ask(ctx, area.probe, project)
        if area.area == "project":
            project = _first_project(answers[area.area])
    return TokenScopes(areas=tuple(_area(area, answers[area.area]) for area in AREAS))


check_token_scopes = tool(
    name=SCOPE_CHECK,
    description=(
        "Checks which PAT scope areas the source token holds, with one small request per area,"
        " and names the read tools each area serves."
    ),
    domain=Domain.GOVERNANCE,
    role=Role.READ,
    input_model=OrgArgs,
    output_model=TokenScopes,
    endpoint_class="ado.rest.read",
    scope=org_scope,
)(check_token_scopes_fn)
