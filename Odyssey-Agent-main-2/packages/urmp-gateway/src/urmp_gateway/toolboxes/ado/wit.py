from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role
from urmp_contracts.tools.ado import (
    ProjectArgs,
    WorkItemCount,
    WorkItemTypeInfo,
    WorkItemTypes,
)

from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.ado.base import API_7_1, get_object, list_values, segment
from urmp_gateway.toolboxes.ado.git import project_scope
from urmp_gateway.toolboxes.records import json_object, provider_record, unreadable

# Work items are counted through Analytics OData, a GET: WIQL, which Appendix A names, is a
# POST, and the source org is read with GETs only (ADR-041). $count alone answers text/html,
# which the ADO dialect refuses as a sign-in page, so the count comes as an aggregate.
ANALYTICS = "analytics.dev.azure.com"
WORK_ITEM_COUNT = {"$apply": "aggregate($count as Count)"}


def work_items_path(project: str) -> str:
    return f"/{segment(project)}/_odata/v4.0-preview/WorkItems"


# Analytics leaves out deleted work items and trails the work item store by a few minutes.
async def count_work_items_fn(ctx: ToolContext, args: ProjectArgs) -> WorkItemCount:
    path = work_items_path(args.project)
    response = await ctx.ado.get(path, host=ANALYTICS, params=dict(WORK_ITEM_COUNT))
    value = json_object(response.json(), path).get("value")
    if not isinstance(value, list) or len(value) > 1:
        raise unreadable(path, "aggregate response has no single-row value array")
    if not value:
        return WorkItemCount(count=0)
    count = json_object(value[0], path).get("Count")
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        raise unreadable(path, "Count is not a whole number")
    return WorkItemCount(count=count)


count_work_items = tool(
    name="ado.wit.count_work_items",
    description="Counts the work items of a project, deleted ones left out, through Analytics.",
    domain=Domain.WORK_TRACKING,
    role=Role.READ,
    input_model=ProjectArgs,
    output_model=WorkItemCount,
    endpoint_class="ado.analytics",
    scope=project_scope,
)(count_work_items_fn)


# ADO's own categories for types people do not plan with: its internal plumbing, and Test Plans'.
HIDDEN_CATEGORY = "Microsoft.HiddenCategory"
TEST_CATEGORIES = frozenset({
    "Microsoft.TestCaseCategory", "Microsoft.TestPlanCategory", "Microsoft.TestSuiteCategory",
    "Microsoft.SharedParameterCategory", "Microsoft.SharedStepCategory",
})  # fmt: skip


def _order(state: dict[str, JsonValue]) -> int:
    order = state.get("order")
    return order if isinstance(order, int) else 0


async def _categories(ctx: ToolContext, project: str) -> dict[str, str]:
    path = f"/{segment(project)}/_apis/wit/workitemtypecategories"
    found: dict[str, str] = {}
    for raw in await list_values(ctx, path, API_7_1):
        reference = raw.get("referenceName")
        kind = "hidden" if reference == HIDDEN_CATEGORY else "test" if (
            reference in TEST_CATEGORIES
        ) else None  # fmt: skip
        members = raw.get("workItemTypes")
        for member in members if kind and isinstance(members, list) else []:
            if isinstance(member, dict) and isinstance(name := member.get("name"), str):
                found.setdefault(name, str(kind))
    return found


# The work item types of the project's process (doc 10, 12.3; ADR-069), with their states and
# category. The process API answers without the form layouts the project API always sends
# (17 KB against 760 KB a project); its hidden internal types are not listed, and need not be.
async def list_work_item_types_fn(ctx: ToolContext, args: ProjectArgs) -> WorkItemTypes:
    project_path = f"/_apis/projects/{segment(args.project)}"
    project = await get_object(ctx, project_path, {**API_7_1, "includeCapabilities": "true"})
    capabilities = project.get("capabilities")
    template = capabilities.get("processTemplate") if isinstance(capabilities, dict) else None
    process = template.get("templateTypeId") if isinstance(template, dict) else None
    if not isinstance(process, str):
        raise unreadable(project_path, "the project names no process")
    categories = await _categories(ctx, args.project)
    path = f"/_apis/work/processes/{segment(process)}/workitemtypes"
    found: list[WorkItemTypeInfo] = []
    for raw in await list_values(ctx, path, {**API_7_1, "$expand": "states"}):
        states = raw.get("states")
        listed = [st for st in (states if isinstance(states, list) else []) if isinstance(st, dict)]
        listed.sort(key=_order)
        values: dict[str, JsonValue] = {
            "name": raw.get("name"), "reference_name": raw.get("referenceName"),
            "category": categories.get(str(raw.get("name")), "standard"),
            "color": raw.get("color"), "icon": raw.get("icon"),
            "disabled": bool(raw.get("isDisabled")),
            "states": [{"name": st.get("name"), "category": st.get("stateCategory"),
                        "color": st.get("color")} for st in listed],
        }  # fmt: skip
        found.append(provider_record(WorkItemTypeInfo, values, path))
    return WorkItemTypes(items=tuple(found))


list_work_item_types = tool(
    name="ado.wit.list_work_item_types",
    description=(
        "Lists the work item types of a project with their states and category: standard,"
        " hidden (ADO's internal types) or test (Test Plans)."
    ),
    domain=Domain.WORK_TRACKING,
    role=Role.READ,
    input_model=ProjectArgs,
    output_model=WorkItemTypes,
    endpoint_class="ado.rest.read",
    scope=project_scope,
)(list_work_item_types_fn)
