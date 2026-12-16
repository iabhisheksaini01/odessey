from typing import Any

import httpx
import pytest
from ado_replay import AdoReplay, call
from urmp_contracts.tools.ado import WikiPages

pytestmark = pytest.mark.unit

# Wiki pages (doc 10, 12.3 L8; ADR-077): the tree of every wiki of a project, read without page
# text, flattened parents first; the wiki's root ("/") is not a page.
WIKI_ID = "4f2b1c0e-1d2a-4c3b-9e8f-7a6b5c4d3e2f"
WIKIS = {"count": 1, "value": [{
    "id": WIKI_ID, "name": "Payments.wiki", "type": "projectWiki",
    "projectId": "6ce954b1-ce1f-45d1-b94d-e6bf2464ba2c",
    "repositoryId": "7d41c2aa-0000-4000-8000-000000000001", "mappedPath": "/",
}]}  # fmt: skip


def page(path: str, order: int, *children: dict[str, Any]) -> dict[str, Any]:
    return {"path": path, "order": order, "gitItemPath": f"{path}.md".replace(" ", "-"),
            "isParentPage": bool(children), "subPages": list(children),
            "content": "secret text", "remoteUrl": "https://x/y"}  # fmt: skip


TREE = {"path": "/", "order": 0, "gitItemPath": "/.order", "isParentPage": True, "subPages": [
    page("/Home", 0),
    page("/Runbooks", 1, page("/Runbooks/Deploy", 0), page("/Runbooks/Rollback", 1)),
]}  # fmt: skip


def replay(tree: dict[str, Any] = TREE) -> AdoReplay:
    return AdoReplay({
        "/Payments/_apis/wiki/wikis": httpx.Response(200, json=WIKIS),
        f"/Payments/_apis/wiki/wikis/{WIKI_ID}/pages": httpx.Response(200, json=tree),
    })  # fmt: skip


async def pages(found: AdoReplay) -> WikiPages:
    result = await call(found, "ado.wiki.list_pages", project="Payments")
    assert isinstance(result, WikiPages)
    return result


async def test_the_tree_is_flattened_parents_first_without_the_root() -> None:
    found = await pages(replay())
    assert [(p.path, p.order, p.is_parent_page) for p in found.items] == [
        ("/Home", 0, False), ("/Runbooks", 1, True),
        ("/Runbooks/Deploy", 0, False), ("/Runbooks/Rollback", 1, False),
    ]  # fmt: skip
    assert {p.wiki_name for p in found.items} == {"Payments.wiki"}
    assert found.items[2].git_item_path == "/Runbooks/Deploy.md"


async def test_page_text_is_not_asked_for_nor_kept() -> None:
    source = replay()
    found = await pages(source)
    assert "secret text" not in found.model_dump_json()
    asked = dict(source.requests[1].url.params)
    assert (asked["includeContent"], asked["recursionLevel"], asked["path"]) == (
        "false", "full", "/",
    )  # fmt: skip


async def test_a_wiki_with_only_its_root_has_no_pages() -> None:
    empty = {"path": "/", "order": 0, "gitItemPath": "/.order", "isParentPage": False}
    assert (await pages(replay(empty))).items == ()


# A code wiki's folder page has sub-pages but no file of its own (observed on the live org).
async def test_a_folder_page_without_a_file_is_kept() -> None:
    folder = {
        "path": "/Guides",
        "order": 0,
        "isParentPage": True,
        "subPages": [page("/Guides/A", 0)],
    }
    tree = {"path": "/", "order": 0, "subPages": [folder]}
    found = await pages(replay(tree))
    assert [(p.path, p.git_item_path) for p in found.items] == [
        ("/Guides", None), ("/Guides/A", "/Guides/A.md"),
    ]  # fmt: skip
