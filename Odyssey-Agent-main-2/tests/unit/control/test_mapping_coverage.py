from pathlib import Path
from typing import Any

import pytest
from pack_builder import write_map, write_pack, write_skill
from urmp_contracts.errors import ConfigError
from urmp_contracts.skill_pack import load_skill_pack
from urmp_control.engines.mapping.coverage import Requirement, check_coverage

pytestmark = pytest.mark.unit

REQUIREMENT = Requirement(label="items", source="code.item", target="code.target-item")
TEST = [{"input": {"name": "a"}, "emit": {"name": "a"}}]
NATIVE: dict[str, Any] = {"id": "item#all", "emit": {"name": "$.name"}, "lowering": "native"}
TARGET_SKILL: dict[str, Any] = {
    "similarity": {"identity_key": ["name"]},
    "extract_mode": None,
    "unreadable_policy": None,
}


def source_map(rule: dict[str, Any] = NATIVE, tool: str = "src.items.list") -> dict[str, Any]:
    return {
        "from": tool,
        "to": "canonical",
        "signature": "src.item",
        "rules": [{**rule, "tests": TEST}],
    }


def target_map() -> dict[str, Any]:
    return {
        "from": "canonical",
        "to": "github",
        "signature": "item",
        "rules": [{**NATIVE, "tests": TEST}],
    }


def pack(tmp_path: Path) -> Path:
    root = write_pack(tmp_path)
    write_skill(root, domain="code", name="item")
    write_map(root, "src__canonical", "item", source_map())
    write_skill(root, provider="github", domain="code", name="target-item", front=TARGET_SKILL)
    write_map(root, "canonical__github", "item", target_map())
    return root


def covered(root: Path, requirement: Requirement = REQUIREMENT) -> Any:
    [result] = check_coverage(
        load_skill_pack(root),
        [requirement],
        source_provider="provider-a",
        target_provider="github",
    )
    return result


def test_source_skill_map_target_skill_and_target_map_cover_an_entity(tmp_path: Path) -> None:
    result = covered(pack(tmp_path))
    assert result.covered
    assert result.source_maps == ("mappings/src__canonical/item.map.yaml",)
    assert result.target_maps == ("mappings/canonical__github/item.map.yaml",)


def test_missing_source_skill_is_not_covered(tmp_path: Path) -> None:
    other = Requirement(label="items", source="code.other", target="code.target-item")
    result = covered(pack(tmp_path), other)
    assert (result.source_skill, result.covered) == (False, False)


def test_source_map_must_read_a_tool_the_source_skill_grants(tmp_path: Path) -> None:
    root = pack(tmp_path)
    write_map(root, "src__canonical", "item", source_map(tool="src.items.get"))
    result = covered(root)
    assert (result.source_maps, result.covered) == ((), False)


def test_missing_target_skill_is_not_covered(tmp_path: Path) -> None:
    other = Requirement(label="items", source="code.item", target="code.other")
    result = covered(pack(tmp_path), other)
    assert (result.target_skill, result.covered) == (False, False)


def test_target_map_must_share_the_source_map_name(tmp_path: Path) -> None:
    root = pack(tmp_path)
    (root / "mappings" / "canonical__github" / "item.map.yaml").rename(
        root / "mappings" / "canonical__github" / "other.map.yaml"
    )
    result = covered(root)
    assert (result.target_maps, result.covered) == ((), False)


def test_catch_all_gap_rule_stands_in_for_the_target(tmp_path: Path) -> None:
    root = write_pack(tmp_path)
    write_skill(root, domain="code", name="item")
    gap = {"id": "item#gap", "emit": {}, "lowering": "gap"}
    write_map(root, "src__canonical", "item", source_map(gap))
    result = covered(root)
    assert result.gap_rules == ("item#gap",)
    assert result.covered


@pytest.mark.parametrize(
    "rule",
    [
        {"id": "item#gap", "match": {"name": "a"}, "emit": {}, "lowering": "gap"},
        {"id": "item#gap", "when": {"target.plan": "free"}, "emit": {}, "lowering": "gap"},
        {"id": "item#gap", "emit": {}, "lowering": "gap", "continue": True},
    ],
    ids=["has-match", "has-when", "continues"],
)
def test_only_an_unconditional_ending_gap_rule_counts(tmp_path: Path, rule: dict[str, Any]) -> None:
    root = write_pack(tmp_path)
    write_skill(root, domain="code", name="item")
    write_map(root, "src__canonical", "item", source_map(rule))
    assert covered(root).gap_rules == ()


def test_map_that_does_not_load_is_an_error(tmp_path: Path) -> None:
    root = pack(tmp_path)
    write_map(root, "src__canonical", "broken", {"from": "src.items.list"})
    with pytest.raises(ConfigError, match=r"broken\.map\.yaml"):
        covered(root)


def test_one_result_per_requirement_in_order(tmp_path: Path) -> None:
    requirements = [
        Requirement(label="b", source="code.item", target="code.target-item"),
        Requirement(label="a", source="code.none", target="code.none"),
    ]
    results = check_coverage(
        load_skill_pack(pack(tmp_path)),
        requirements,
        source_provider="provider-a",
        target_provider="github",
    )
    assert [(r.label, r.covered) for r in results] == [("b", True), ("a", False)]


def test_source_skill_of_another_provider_does_not_count(tmp_path: Path) -> None:
    root = write_pack(tmp_path)
    write_skill(root, provider="github", domain="code", name="item")
    write_map(root, "src__canonical", "item", source_map())
    result = covered(root)
    assert (result.source_skill, result.source_maps) == (False, ())
