from urllib.parse import quote

from pydantic import JsonValue

from urmp_gateway.registry import ToolContext
from urmp_gateway.toolboxes.records import json_object, unreadable

PAGE = "100"


def org_path(org: str, *parts: str) -> str:
    return "/".join(["/orgs", quote(org, safe=""), *(quote(p, safe="") for p in parts)])


def repo_path(org: str, repo: str, *parts: str) -> str:
    return "/".join(["/repos", quote(org, safe=""), quote(repo, safe=""), *parts])


# Every object of a list endpoint, across all its pages.
async def listed(
    ctx: ToolContext, path: str, params: dict[str, str] | None = None
) -> list[dict[str, JsonValue]]:
    found: list[dict[str, JsonValue]] = []
    async for page in ctx.github.pages(path, params={"per_page": PAGE, **(params or {})}):
        body = page.json()
        if not isinstance(body, list):
            raise unreadable(path, "expected a list")
        found += [json_object(item, path) for item in body]
    return found
