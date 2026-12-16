import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from pack_builder import write_map, write_pack, write_skill
from repo_layout import REPO_ROOT
from skills_coverage import REQUIREMENTS, inventory_counts, load_requirements, main

pytestmark = pytest.mark.unit

# The shape of a golden inventory with placeholder content: org-level lists and counts, and a
# container of scopes whose own keys are entity types.
GOLDEN: dict[str, Any] = {
    "org": "org-a",
    "captured_at": "2026-01-01T00:00:00Z",
    "people": [{"name": "a"}, {"name": "b"}],
    "addons": [],
    "scopes": {
        "scope-a": {"items": [1, 2], "notes": 3, "empty": []},
        "scope-b": {"items": [3], "notes": 0, "empty": []},
    },
}


def test_counts_lists_numbers_and_nested_scopes() -> None:
    assert inventory_counts(GOLDEN) == {
        "people": 2,
        "addons": 0,
        "scopes": 2,
        "items": 3,
        "notes": 3,
        "empty": 0,
    }


def test_text_values_are_not_entity_types() -> None:
    assert "org" not in inventory_counts(GOLDEN)


def test_flags_are_not_entity_types() -> None:
    assert inventory_counts({"archived": True, "items": [1]}) == {"items": 1}


def test_repository_requirements_load() -> None:
    requirements = load_requirements(REQUIREMENTS)
    assert requirements
    assert all(r.label == label for label, r in requirements.items())


def test_requirement_entities_must_be_domain_and_name(tmp_path: Path) -> None:
    path = tmp_path / "req.yaml"
    path.write_text(yaml.safe_dump({"items": {"source": "nodomain", "target": "code.x"}}), "utf-8")
    with pytest.raises(ValueError, match="items"):
        load_requirements(path)


def test_requirement_domain_must_be_a_known_domain(tmp_path: Path) -> None:
    path = tmp_path / "req.yaml"
    path.write_text(
        yaml.safe_dump({"items": {"source": "nodomain.x", "target": "code.x"}}), "utf-8"
    )
    with pytest.raises(ValueError, match="unknown domain"):
        load_requirements(path)


def write_case(tmp_path: Path, golden: dict[str, Any], requirements: dict[str, Any]) -> list[str]:
    root = write_pack(tmp_path / "skills")
    write_skill(root, provider="azure-devops", domain="code", name="item")
    gap = {"id": "item#gap", "emit": {}, "lowering": "gap"}
    rules = [{**gap, "tests": [{"input": {}, "emit": {}}]}]
    content = {"from": "src.items.list", "to": "canonical", "signature": "x", "rules": rules}
    write_map(root, "src__canonical", "item", content)
    (tmp_path / "golden.json").write_text(json.dumps(golden), "utf-8")
    (tmp_path / "req.yaml").write_text(yaml.safe_dump(requirements), "utf-8")
    return [
        "--golden", str(tmp_path / "golden.json"),
        "--requirements", str(tmp_path / "req.yaml"),
        "--skills", str(root),
        "--profile", str(REPO_ROOT / "config" / "profiles" / "example.yaml"),
    ]  # fmt: skip


COVERED = {"items": {"source": "code.item", "target": "code.item"}}


def test_full_coverage_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(write_case(tmp_path, {"items": [1]}, COVERED)) == 0
    assert "items" in capsys.readouterr().out


def test_missing_coverage_fails_and_names_what_is_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    requirements = {**COVERED, "people": {"source": "identity.user", "target": "identity.user"}}
    assert main(write_case(tmp_path, {"items": [1], "people": [1]}, requirements)) == 1
    line = next(x for x in capsys.readouterr().out.splitlines() if x.startswith("people"))
    assert "source skill" in line


def test_absent_entity_types_need_no_coverage(tmp_path: Path) -> None:
    requirements = {**COVERED, "people": {"source": "identity.user", "target": "identity.user"}}
    assert main(write_case(tmp_path, {"items": [1], "people": []}, requirements)) == 0


def test_inventory_key_without_a_requirement_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(write_case(tmp_path, {"items": [1], "extra": [1]}, COVERED)) == 2
    assert "extra" in capsys.readouterr().err
