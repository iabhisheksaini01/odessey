import re
from urllib.parse import urlsplit

from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role
from urmp_contracts.tools.ado import (
    ConnectionData,
    OrgArgs,
    OrgRegion,
    Project,
    ProjectArgs,
    ProjectDetails,
    Projects,
    Team,
    Teams,
)

from urmp_gateway.pipeline.scope import Scope
from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.ado.base import API_7_1, get_object, list_values, segment, untrusted
from urmp_gateway.toolboxes.ado.git import project_scope
from urmp_gateway.toolboxes.records import json_object, provider_record, unreadable

CONNECTION_DATA_VERSION = {"api-version": "7.1-preview"}
# The process template and version control are returned only with includeCapabilities.
PROJECT_CAPABILITIES = {**API_7_1, "includeCapabilities": "true"}
# The teams API pages with $top and $skip, not a continuation token (observed on the live org).
TEAMS_PAGE = 100
# Only IncludeServices returns the access mappings, which hold the org's scale unit host; ADO
# has no region field (doc 10, 6.1; observed on the live org).
CONNECTION_SERVICES = {"connectOptions": "IncludeServices", **CONNECTION_DATA_VERSION}
HOST_GUID_MAPPING = "HostGuidAccessMapping"
# An Entra identity's descriptor is <type>;<tenant id>\<account>.
ENTRA_DESCRIPTOR = re.compile(
    r"^[^;]+;([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\\"
)


def org_scope(args: OrgArgs) -> Scope:
    return Scope(provider="ado")


async def get_connection_data_fn(ctx: ToolContext, args: OrgArgs) -> ConnectionData:
    path = "/_apis/connectionData"
    body = await get_object(ctx, path, CONNECTION_DATA_VERSION)
    user = json_object(body.get("authenticatedUser"), path)
    return provider_record(
        ConnectionData,
        {
            "instance_id": body.get("instanceId"),
            "deployment_id": body.get("deploymentId"),
            "deployment_type": body.get("deploymentType"),
            "authenticated_user_id": user.get("id"),
        },
        path,
    )


def _scale_unit(location: dict[str, JsonValue], what: str) -> str | None:
    mappings = location.get("accessMappings")
    for mapping in mappings if isinstance(mappings, list) else ():
        entry = json_object(mapping, what)
        point = entry.get("accessPoint")
        if entry.get("moniker") == HOST_GUID_MAPPING and isinstance(point, str):
            host = urlsplit(point).hostname
            return host.split(".")[0] if host else None
    return None


def _tenant(identity: dict[str, JsonValue]) -> str | None:
    descriptor = identity.get("descriptor")
    found = ENTRA_DESCRIPTOR.match(descriptor) if isinstance(descriptor, str) else None
    return found[1] if found else None


async def get_org_region_fn(ctx: ToolContext, args: OrgArgs) -> OrgRegion:
    path = "/_apis/connectionData"
    body = await get_object(ctx, path, CONNECTION_SERVICES)
    location = json_object(body.get("locationServiceData"), path)
    return provider_record(
        OrgRegion,
        {
            "deployment_type": body.get("deploymentType"),
            "scale_unit": _scale_unit(location, path),
            "tenant_id": _tenant(json_object(body.get("authenticatedUser"), path)),
        },
        path,
    )


def project_record(raw: dict[str, JsonValue], what: str) -> Project:
    return provider_record(
        Project,
        {
            "id": raw.get("id"),
            "name": raw.get("name"),
            "description": untrusted(
                raw.get("description"), f"ado:project/{raw.get('id')}#description"
            ),
            "state": raw.get("state"),
            "visibility": raw.get("visibility"),
            "revision": raw.get("revision"),
            "last_update_time": raw.get("lastUpdateTime"),
        },
        what,
    )


async def list_projects_fn(ctx: ToolContext, args: OrgArgs) -> Projects:
    path = "/_apis/projects"
    raw = await list_values(ctx, path, API_7_1)
    return Projects(items=tuple(project_record(item, path) for item in raw))


def _object(raw: JsonValue, what: str) -> dict[str, JsonValue]:
    return json_object(raw if isinstance(raw, dict) else {}, what)


async def get_project_fn(ctx: ToolContext, args: ProjectArgs) -> ProjectDetails:
    path = f"/_apis/projects/{segment(args.project)}"
    raw = await get_object(ctx, path, PROJECT_CAPABILITIES)
    capabilities = _object(raw.get("capabilities"), path)
    process = _object(capabilities.get("processTemplate"), path)
    control = _object(capabilities.get("versioncontrol"), path)
    team = _object(raw.get("defaultTeam"), path)
    return provider_record(
        ProjectDetails,
        {
            **project_record(raw, path).model_dump(mode="json"),
            "process_template": process.get("templateName"),
            "process_template_id": process.get("templateTypeId"),
            "source_control": control.get("sourceControlType"),
            "default_team_id": team.get("id"),
            "default_team_name": team.get("name"),
        },
        path,
    )


# A list the core API pages with $top and $skip: a short page is the last.
async def skipped(ctx: ToolContext, path: str) -> list[dict[str, JsonValue]]:
    found: list[dict[str, JsonValue]] = []
    while True:
        params = {**API_7_1, "$top": str(TEAMS_PAGE), "$skip": str(len(found))}
        body = json_object((await ctx.ado.get(path, params=params)).json(), path)
        page = body.get("value")
        if not isinstance(page, list):
            raise unreadable(path, "list response has no value array")
        found += [json_object(item, path) for item in page]
        if len(page) < TEAMS_PAGE:
            return found


async def list_teams_fn(ctx: ToolContext, args: ProjectArgs) -> Teams:
    path = f"/_apis/projects/{segment(args.project)}/teams"
    return Teams(items=tuple(team_record(raw, path) for raw in await skipped(ctx, path)))


def team_record(raw: dict[str, JsonValue], what: str) -> Team:
    return provider_record(
        Team,
        {
            "id": raw.get("id"),
            "name": raw.get("name"),
            "description": untrusted(
                raw.get("description"), f"ado:team/{raw.get('id')}#description"
            ),
            "project_id": raw.get("projectId"),
            "project_name": raw.get("projectName"),
        },
        what,
    )


get_connection_data = tool(
    name="ado.core.get_connection_data",
    description=(
        "Gets the id of the identity the gateway connects as and the organization's instance"
        " and deployment ids."
    ),
    domain=Domain.GOVERNANCE,
    role=Role.READ,
    input_model=OrgArgs,
    output_model=ConnectionData,
    endpoint_class="ado.rest.read",
    scope=org_scope,
)(get_connection_data_fn)

get_org_region = tool(
    name="ado.core.get_org_region",
    description=(
        "Gets where the organization is hosted: its deployment type, its scale unit and the"
        " Entra tenant of the identity the gateway connects as."
    ),
    domain=Domain.GOVERNANCE,
    role=Role.READ,
    input_model=OrgArgs,
    output_model=OrgRegion,
    endpoint_class="ado.rest.read",
    scope=org_scope,
)(get_org_region_fn)

list_projects = tool(
    name="ado.core.list_projects",
    description=(
        "Lists the projects of the organization with their visibility, state and last update time."
    ),
    domain=Domain.PROJECT,
    role=Role.READ,
    input_model=OrgArgs,
    output_model=Projects,
    endpoint_class="ado.rest.read",
    scope=org_scope,
)(list_projects_fn)

get_project = tool(
    name="ado.core.get_project",
    description=(
        "Gets one project by name with its visibility, state, the process it was created from,"
        " its version control and its default team."
    ),
    domain=Domain.PROJECT,
    role=Role.READ,
    input_model=ProjectArgs,
    output_model=ProjectDetails,
    endpoint_class="ado.rest.read",
    scope=project_scope,
)(get_project_fn)

list_teams = tool(
    name="ado.core.list_teams",
    description="Lists every team of a project with its id and project.",
    domain=Domain.PROJECT,
    role=Role.READ,
    input_model=ProjectArgs,
    output_model=Teams,
    endpoint_class="ado.rest.read",
    scope=project_scope,
)(list_teams_fn)
