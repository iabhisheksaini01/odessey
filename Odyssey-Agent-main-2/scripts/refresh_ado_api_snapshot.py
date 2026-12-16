import json
import sys
import urllib.request
from pathlib import Path

from pydantic import BaseModel, ConfigDict
from urmp_contracts.api_coverage import ApiArea, ApiGroup, ApiSnapshot
from urmp_contracts.canonical.entity import sorted_unique

API_VERSION = "7.2"
TOC_URL = (
    "https://learn.microsoft.com/en-us/rest/api/azure/devops/toc.json"
    f"?view=azure-devops-rest-{API_VERSION}"
)
REPO_ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT_PATH = REPO_ROOT / "skills" / "providers" / "azure-devops" / "api-snapshot.json"
TIMEOUT_SECONDS = 30


class TocNode(BaseModel):
    model_config = ConfigDict(extra="ignore")
    toc_title: str
    href: str | None = None
    children: list["TocNode"] = []


def _title(node: TocNode) -> str:
    return " ".join(node.toc_title.split())


# A group's first child is its overview page at "{area}/{group}"; every other child is one
# operation at "{area}/{group}/{operation}". Groups with no children are area overviews.
def _group(node: TocNode) -> tuple[str, str, ApiGroup]:
    overview, *operations = node.children
    area, _, group = (overview.href or "").partition("/")
    prefix = f"{area}/{group}/"
    names = []
    for operation in operations:
        href = operation.href or ""
        if not href.startswith(prefix) or "/" in href.removeprefix(prefix):
            raise ValueError(f"unexpected operation link {href!r} under {prefix}")
        names.append(href.removeprefix(prefix))
    return area, group, ApiGroup(title=_title(node), operations=sorted_unique(names))


def snapshot_from_toc(toc: dict[str, object]) -> ApiSnapshot:
    raw_items = toc.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("toc.json has no items list")
    items = [TocNode.model_validate(item) for item in raw_items]
    areas: dict[str, ApiArea] = {}
    for item in items:
        groups: dict[str, ApiGroup] = {}
        area_slugs: set[str] = set()
        for child in item.children:
            if not child.children:
                continue
            area_slug, group_slug, group = _group(child)
            if group_slug in groups:
                raise ValueError(f"group {area_slug}/{group_slug} appears twice")
            area_slugs.add(area_slug)
            groups[group_slug] = group
        if len(area_slugs) > 1:
            raise ValueError(f"area {_title(item)!r} links to several areas: {sorted(area_slugs)}")
        if groups:
            (area_slug,) = area_slugs
            if area_slug in areas:
                raise ValueError(f"area {area_slug} appears twice")
            areas[area_slug] = ApiArea(title=_title(item), groups=dict(sorted(groups.items())))
    return ApiSnapshot(
        provider="azure-devops",
        api_version=API_VERSION,
        source=TOC_URL,
        areas=dict(sorted(areas.items())),
    )


def render(snapshot: ApiSnapshot) -> str:
    return json.dumps(snapshot.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"


def fetch_toc() -> dict[str, object]:
    # The URL is a fixed https constant, not user input.
    with urllib.request.urlopen(TOC_URL, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310
        loaded = json.load(response)
    if not isinstance(loaded, dict):
        raise ValueError("toc.json is not an object")
    return loaded


def main() -> int:
    SNAPSHOT_PATH.write_text(render(snapshot_from_toc(fetch_toc())), encoding="utf-8")
    print(f"wrote {SNAPSHOT_PATH.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
