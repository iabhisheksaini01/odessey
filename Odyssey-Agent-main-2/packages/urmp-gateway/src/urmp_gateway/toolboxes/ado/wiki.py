from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role
from urmp_contracts.tools.ado import ProjectArgs, Wiki, WikiPageEntry, WikiPages, Wikis

from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.ado.base import API_7_1, get_object, list_values, segment
from urmp_gateway.toolboxes.ado.git import project_scope
from urmp_gateway.toolboxes.records import json_object, provider_record


def _wiki_record(raw: dict[str, JsonValue], what: str) -> Wiki:
    return provider_record(
        Wiki,
        {
            "id": raw.get("id"),
            "name": raw.get("name"),
            "type": raw.get("type"),
            "project_id": raw.get("projectId"),
            "repository_id": raw.get("repositoryId"),
            "mapped_path": raw.get("mappedPath"),
        },
        what,
    )


# ADO's own record of which repository backs each wiki: project wikis live in a hidden
# repository, code wikis publish a folder of an ordinary one.
async def list_wikis_fn(ctx: ToolContext, args: ProjectArgs) -> Wikis:
    path = f"/{segment(args.project)}/_apis/wiki/wikis"
    raw = await list_values(ctx, path, API_7_1)
    return Wikis(items=tuple(_wiki_record(item, path) for item in raw))


list_wikis = tool(
    name="ado.wiki.list_wikis",
    description=(
        "Lists the wikis of a project with their type (projectWiki or codeWiki) and the id of"
        " the repository behind each."
    ),
    domain=Domain.KNOWLEDGE,
    role=Role.READ,
    input_model=ProjectArgs,
    output_model=Wikis,
    endpoint_class="ado.rest.read",
    scope=project_scope,
)(list_wikis_fn)


# The whole page tree, without page text (includeContent=false), in one read per wiki.
PAGE_TREE = {"path": "/", "recursionLevel": "full", "includeContent": "false", **API_7_1}


def _pages(node: dict[str, JsonValue], wiki: Wiki, what: str) -> list[WikiPageEntry]:
    found: list[WikiPageEntry] = []
    children = node.get("subPages")
    for raw in children if isinstance(children, list) else []:
        page = json_object(raw, what)
        found.append(provider_record(WikiPageEntry, {
            "wiki_id": str(wiki.id), "wiki_name": wiki.name, "path": page.get("path"),
            "order": page.get("order"), "git_item_path": page.get("gitItemPath"),
            "is_parent_page": page.get("isParentPage") is True,
        }, what))  # fmt: skip
        found += _pages(page, wiki, what)
    return found


# Every page of every wiki of a project; the root page ("/") is the wiki itself, not a page.
async def list_pages_fn(ctx: ToolContext, args: ProjectArgs) -> WikiPages:
    found: list[WikiPageEntry] = []
    for wiki in (await list_wikis_fn(ctx, args)).items:
        path = f"/{segment(args.project)}/_apis/wiki/wikis/{wiki.id}/pages"
        found += _pages(await get_object(ctx, path, PAGE_TREE), wiki, path)
    return WikiPages(items=tuple(found))


list_pages = tool(
    name="ado.wiki.list_pages",
    description=(
        "Lists every page of every wiki of a project: its path, its order among its siblings"
        " and the file that holds it, without the page text."
    ),
    domain=Domain.KNOWLEDGE,
    role=Role.READ,
    input_model=ProjectArgs,
    output_model=WikiPages,
    endpoint_class="ado.rest.read",
    scope=project_scope,
)(list_pages_fn)
