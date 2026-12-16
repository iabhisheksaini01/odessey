from pathlib import Path
from typing import Any

import pytest
from pack_builder import (
    EXTRACTOR_FRONT,
    TOOLS,
    extractor,
    write_map,
    write_pack,
    write_skill,
)
from urmp_contracts.skill_pack import load_skill_pack
from urmp_control.engines.mapping.pack import check_extractors, check_mappings, validate_skill_pack

pytestmark = pytest.mark.unit

RULE: dict[str, Any] = {
    "id": "item#name",
    "emit": {"name": "$.name"},
    "lowering": "native",
    "tests": [{"input": {"name": "item-a"}, "emit": {"name": "item-a"}}],
}


def source_map(**changes: Any) -> dict[str, Any]:
    return {
        "from": "src.items.list",
        "to": "canonical",
        "signature": "src.item",
        "rules": [RULE],
        **changes,
    }


def target_map(**changes: Any) -> dict[str, Any]:
    return {**source_map(**changes), "from": "canonical", "to": "github", **changes}


def problems(tmp_path: Path, folder: str, content: dict[str, Any]) -> list[str]:
    root = write_pack(tmp_path)
    write_map(root, folder, "item", content)
    return check_mappings(load_skill_pack(root), TOOLS)


def test_source_and_target_maps_pass(tmp_path: Path) -> None:
    root = write_pack(tmp_path)
    write_map(root, "src__canonical", "item", source_map())
    write_map(root, "canonical__github", "item", target_map())
    assert check_mappings(load_skill_pack(root), TOOLS) == []


def test_failing_inline_test_is_reported_with_the_file(tmp_path: Path) -> None:
    rule = {**RULE, "tests": [{"input": {"name": "item-a"}, "emit": {"name": "item-b"}}]}
    [problem] = problems(tmp_path, "src__canonical", source_map(rules=[rule]))
    assert problem.startswith("mappings/src__canonical/item.map.yaml: item#name test 1: emitted")


def test_rule_without_a_test_is_reported(tmp_path: Path) -> None:
    rule = {**RULE, "tests": []}
    assert problems(tmp_path, "src__canonical", source_map(rules=[rule])) == [
        "mappings/src__canonical/item.map.yaml: rule item#name has no test"
    ]


def test_file_that_does_not_load_is_reported_not_raised(tmp_path: Path) -> None:
    [problem] = problems(tmp_path, "src__canonical", {"from": "src.items.list"})
    assert problem.startswith("mappings/src__canonical/item.map.yaml: ")


def test_source_map_must_read_a_gateway_tool(tmp_path: Path) -> None:
    content = source_map(**{"from": "src.items.gone"})
    assert problems(tmp_path, "src__canonical", content) == [
        "mappings/src__canonical/item.map.yaml: src.items.gone is not a gateway tool"
    ]


def test_source_map_must_read_a_read_tool(tmp_path: Path) -> None:
    content = source_map(**{"from": "src.items.write"})
    assert problems(tmp_path, "src__canonical", content) == [
        "mappings/src__canonical/item.map.yaml: src.items.write has role execute, not read"
    ]


def test_source_map_tool_must_belong_to_the_folder_provider(tmp_path: Path) -> None:
    assert problems(tmp_path, "other__canonical", source_map()) == [
        "mappings/other__canonical/item.map.yaml: src.items.list is not a other tool"
    ]


def test_map_in_a_source_folder_must_produce_canonical(tmp_path: Path) -> None:
    assert problems(tmp_path, "src__canonical", target_map()) == [
        "mappings/src__canonical/item.map.yaml: maps in src__canonical go to canonical"
    ]


def test_map_in_a_target_folder_must_read_canonical(tmp_path: Path) -> None:
    assert problems(tmp_path, "canonical__github", source_map(to="github")) == [
        "mappings/canonical__github/item.map.yaml: maps in canonical__github read canonical"
    ]


def test_map_in_a_target_folder_must_produce_that_target(tmp_path: Path) -> None:
    content = {**target_map(), "to": "canonical"}
    assert problems(tmp_path, "canonical__github", content) == [
        "mappings/canonical__github/item.map.yaml: maps in canonical__github go to github"
    ]


@pytest.mark.parametrize("folder", ["src", "src__dst", "canonical__canonical"])
def test_folder_names_one_side_canonical(tmp_path: Path, folder: str) -> None:
    [problem] = problems(tmp_path, folder, source_map())
    assert problem.endswith("folder must be {source}__canonical or canonical__{target}")


def test_validate_reports_skill_and_mapping_problems_together(tmp_path: Path) -> None:
    root = write_pack(tmp_path)
    write_skill(root, tools={"read": [{"name": "src.items.gone"}]})
    write_map(root, "src__canonical", "item", source_map(rules=[{**RULE, "tests": []}]))
    assert validate_skill_pack(load_skill_pack(root), TOOLS) == [
        "provider-a/code.item@0.1.0: src.items.gone is not a gateway tool",
        "mappings/src__canonical/item.map.yaml: rule item#name has no test",
    ]


def extractor_problems(tmp_path: Path, extract: dict[str, Any], **map_changes: Any) -> list[str]:
    root = write_pack(tmp_path)
    write_skill(root, front=EXTRACTOR_FRONT, extract=extract)
    write_map(root, "src__canonical", "item", source_map(**map_changes))
    return check_extractors(load_skill_pack(root))


class TestExtractors:
    def test_extractor_feeding_a_pack_map_passes(self, tmp_path: Path) -> None:
        assert extractor_problems(tmp_path, extractor()) == []

    def test_records_map_must_be_in_the_pack(self, tmp_path: Path) -> None:
        records = {**extractor()["records"], "map": "src__canonical/other.map.yaml"}
        [problem] = extractor_problems(tmp_path, extractor(records=records))
        assert problem == (
            "provider-a/code.item@0.1.0: extractor records map "
            "src__canonical/other.map.yaml is not in the pack"
        )

    def test_records_map_must_read_the_mapped_call(self, tmp_path: Path) -> None:
        [problem] = extractor_problems(tmp_path, extractor(), **{"from": "src.items.get"})
        assert problem.endswith("records map reads src.items.get, but call items is src.items.list")

    def test_tables_the_map_joins_must_be_built(self, tmp_path: Path) -> None:
        join = {"parents": {"table": "parents_by_id", "key": "$.parent"}}
        [problem] = extractor_problems(tmp_path, extractor(), join=join)
        assert problem.endswith("records map joins tables it does not build: parents_by_id")

    def test_built_tables_satisfy_the_join(self, tmp_path: Path) -> None:
        join = {"parents": {"table": "parents_by_id", "key": "$.parent"}}
        tables = {"parents_by_id": {"from": "items", "key": "$.id"}}
        assert extractor_problems(tmp_path, extractor(tables=tables), join=join) == []

    def test_call_arguments_read_only_inputs(self, tmp_path: Path) -> None:
        call = {
            "id": "items",
            "tool": "src.items.list",
            "args": {"scope": "$.org"},
            "rows": "$.items",
        }
        [problem] = extractor_problems(tmp_path, extractor(calls=[call]))
        assert problem.endswith("call items argument scope reads org, which is not an input")

    def test_template_arguments_read_only_inputs(self, tmp_path: Path) -> None:
        call = {
            "id": "items",
            "tool": "src.items.list",
            "args": {"scope": "p/$.org"},
            "rows": "$.items",
        }
        [problem] = extractor_problems(tmp_path, extractor(calls=[call]))
        assert problem.endswith("reads org, which is not an input")

    def test_a_where_predicate_must_be_well_formed(self, tmp_path: Path) -> None:
        records = {**extractor()["records"], "where": {"$.kind": {"nosuch": 1, "other": 2}}}
        [problem] = extractor_problems(tmp_path, extractor(records=records))
        assert "records where: a predicate is a value or one of" in problem

    def test_a_well_formed_where_passes(self, tmp_path: Path) -> None:
        records = {**extractor()["records"], "where": {"$.kind": {"in": ["a", "b"]}}}
        assert extractor_problems(tmp_path, extractor(records=records)) == []

    # Doc 10, 7.4 (ADR-050).
    def test_an_unknowns_predicate_must_be_well_formed(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path)
        rule = {"kind": "k", "where": {"$.kind": {"nosuch": 1, "other": 2}}, "question": "Q?"}
        write_skill(root, front={**EXTRACTOR_FRONT, "unknowns": [rule]}, extract=extractor())
        write_map(root, "src__canonical", "item", source_map())
        [problem] = check_extractors(load_skill_pack(root))
        assert "unknowns k where: a predicate is a value or one of" in problem

    def test_id_expressions_must_compile(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path)
        ids = {"scope": "$.scope", "source_id": "nosuch($.id)"}
        write_skill(root, front={**EXTRACTOR_FRONT, "ids": ids}, extract=extractor())
        write_map(root, "src__canonical", "item", source_map())
        [problem] = check_extractors(load_skill_pack(root))
        assert "ids source_id: unknown function nosuch" in problem

    def test_validate_includes_extractor_problems(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path)
        records = {**extractor()["records"], "map": "src__canonical/other.map.yaml"}
        write_skill(root, front=EXTRACTOR_FRONT, extract=extractor(records=records))
        assert validate_skill_pack(load_skill_pack(root), TOOLS) == [
            "provider-a/code.item@0.1.0: extractor records map "
            "src__canonical/other.map.yaml is not in the pack"
        ]
