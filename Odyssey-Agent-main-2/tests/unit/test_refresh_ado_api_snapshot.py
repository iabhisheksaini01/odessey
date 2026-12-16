from typing import Any

import pytest
from refresh_ado_api_snapshot import TOC_URL, render, snapshot_from_toc

pytestmark = pytest.mark.unit


def group(title: str, base: str, *operations: str) -> dict[str, Any]:
    pages = [{"toc_title": "Overview", "href": base}]
    pages += [{"toc_title": op.title(), "href": f"{base}/{op}"} for op in operations]
    return {"toc_title": title, "children": pages}


TOC: dict[str, Any] = {
    "items": [
        {"toc_title": "Get started with Azure DevOps & REST", "href": "./"},
        {
            "toc_title": "Git",
            "children": [
                {"toc_title": "Overview", "href": "git/"},
                group("Repositories", "git/repositories", "list", "get-repository", "list"),
                group("Annotated  Tags", "git/annotated-tags", "get"),
            ],
        },
        {"toc_title": "Graph", "children": [group("Users", "graph/users", "list")]},
    ],
    "metadata": {"monikers": ["azure-devops-rest-7.2"]},
}


def test_groups_are_keyed_by_their_link_slugs() -> None:
    snapshot = snapshot_from_toc(TOC)
    assert snapshot.group_keys() == (
        ("git", "annotated-tags"),
        ("git", "repositories"),
        ("graph", "users"),
    )


def test_operations_are_sorted_and_unique() -> None:
    repositories = snapshot_from_toc(TOC).areas["git"].groups["repositories"]
    assert repositories.operations == ("get-repository", "list")


def test_titles_collapse_repeated_spaces() -> None:
    assert snapshot_from_toc(TOC).areas["git"].groups["annotated-tags"].title == "Annotated Tags"


def test_snapshot_records_its_source_and_version() -> None:
    snapshot = snapshot_from_toc(TOC)
    assert (snapshot.provider, snapshot.api_version, snapshot.source) == (
        "azure-devops",
        "7.2",
        TOC_URL,
    )


def test_operation_outside_its_group_is_rejected() -> None:
    stray = group("Refs", "git/refs", "list")
    stray["children"].append({"toc_title": "Get", "href": "git/commits/get"})
    with pytest.raises(ValueError, match="git/commits/get"):
        snapshot_from_toc({"items": [{"toc_title": "Git", "children": [stray]}]})


def test_duplicate_group_is_rejected() -> None:
    twice = [group("Refs", "git/refs", "list"), group("Refs", "git/refs", "get")]
    with pytest.raises(ValueError, match="git/refs"):
        snapshot_from_toc({"items": [{"toc_title": "Git", "children": twice}]})


def test_toc_without_items_is_rejected() -> None:
    with pytest.raises(ValueError, match="items"):
        snapshot_from_toc({"metadata": {}})


def test_render_is_stable_json_with_trailing_newline() -> None:
    text = render(snapshot_from_toc(TOC))
    assert text == render(snapshot_from_toc(TOC))
    assert text.endswith("}\n")


def test_area_linking_to_two_slugs_is_rejected() -> None:
    mixed = [group("Refs", "git/refs", "list"), group("Users", "graph/users", "list")]
    with pytest.raises(ValueError, match="several areas"):
        snapshot_from_toc({"items": [{"toc_title": "Git", "children": mixed}]})
