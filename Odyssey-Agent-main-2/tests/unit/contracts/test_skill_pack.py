import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pack_builder import EXTRACTOR_FRONT, TOOLS, extractor, write_map, write_pack, write_skill
from urmp_contracts.errors import ConfigError
from urmp_contracts.skill_pack import (
    ToolInfo,
    build_skills_index,
    check_skills,
    load_skill_pack,
    pack_hash,
)

pytestmark = pytest.mark.unit


class TestPackHash:
    # The same value as: find . -type f | sed 's|^\./||' | LC_ALL=C sort | xargs shasum -a 256
    # | shasum -a 256, run in the pack folder. Receipts and manifests pin it, so it must not move.
    def test_hash_is_sha256_over_sorted_file_digests_and_paths(self, tmp_path: Path) -> None:
        (tmp_path / "VERSION").write_text("0.1.0\n", encoding="utf-8")
        (tmp_path / "a").mkdir()
        (tmp_path / "a" / "b.txt").write_text("b", encoding="utf-8")
        (tmp_path / "Z.md").write_text("z", encoding="utf-8")
        expected = "5de8672bc5d86ad9aedf6087e92ce7585ecb3a1e9ed1ee1a05c01006e7a55e66"
        assert pack_hash(tmp_path) == f"sha256:{expected}"

    def test_changing_a_file_changes_the_hash(self, tmp_path: Path) -> None:
        file = write_pack(tmp_path) / "VERSION"
        before = pack_hash(tmp_path)
        file.write_text("0.1.1\n", encoding="utf-8")
        assert pack_hash(tmp_path) != before

    def test_moving_a_file_changes_the_hash(self, tmp_path: Path) -> None:
        (tmp_path / "a.txt").write_text("x", encoding="utf-8")
        before = pack_hash(tmp_path)
        (tmp_path / "a.txt").rename(tmp_path / "b.txt")
        assert pack_hash(tmp_path) != before

    def test_empty_folders_do_not_change_the_hash(self, tmp_path: Path) -> None:
        write_pack(tmp_path)
        before = pack_hash(tmp_path)
        (tmp_path / "empty").mkdir()
        assert pack_hash(tmp_path) == before

    def test_a_link_in_the_pack_is_refused(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside.txt"
        outside.write_text("secret", encoding="utf-8")
        root = write_pack(tmp_path / "pack")
        os.symlink(outside, root / "link.txt")
        with pytest.raises(ConfigError, match=r"link\.txt"):
            pack_hash(root)


class TestLoad:
    def test_skills_are_keyed_by_ref(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path)
        write_skill(root)
        pack = load_skill_pack(root)
        assert list(pack.skills) == ["provider-a/code.item@0.1.0"]

    def test_pack_ref_and_hash_come_from_the_folder(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path, "1.2.3")
        write_skill(root)
        pack = load_skill_pack(root)
        assert (pack.version, pack.digest) == ("1.2.3", pack_hash(root))
        assert pack.ref == "urmp-skills@1.2.3"

    def test_map_files_are_listed_in_order(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path)
        write_map(root, "src__canonical", "b", {})
        write_map(root, "canonical__dst", "a", {})
        pack = load_skill_pack(root)
        relative = [p.relative_to(root).as_posix() for p in pack.map_files]
        assert relative == [
            "mappings/canonical__dst/a.map.yaml",
            "mappings/src__canonical/b.map.yaml",
        ]

    def test_missing_folder_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="not a folder"):
            load_skill_pack(tmp_path / "nowhere")

    def test_missing_version_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="VERSION"):
            load_skill_pack(tmp_path)

    def test_version_must_be_semver(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="VERSION"):
            load_skill_pack(write_pack(tmp_path, "1.2"))

    def test_skill_folder_without_skill_file_is_refused(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path)
        (root / "providers" / "provider-a" / "code" / "stray").mkdir(parents=True)
        with pytest.raises(ConfigError, match=r"providers/provider-a/code/stray: SKILL\.md"):
            load_skill_pack(root)

    def test_every_broken_skill_is_named_in_one_error(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path)
        write_skill(root, name="one", front={"version": "x"})
        write_skill(root, name="two", front={"version": "y"})
        with pytest.raises(ConfigError) as caught:
            load_skill_pack(root)
        assert "code/one" in str(caught.value)
        assert "code/two" in str(caught.value)


def problems_for(root: Path, tools: dict[str, ToolInfo] = TOOLS) -> list[str]:
    return check_skills(load_skill_pack(root), tools)


class TestCheckSkills:
    def test_clean_pack_has_no_problems(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path)
        write_skill(root)
        assert problems_for(root) == []

    def test_unknown_tool_is_reported(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path)
        write_skill(root, tools={"read": [{"name": "src.items.gone"}]})
        assert problems_for(root) == [
            "provider-a/code.item@0.1.0: src.items.gone is not a gateway tool"
        ]

    @pytest.mark.parametrize(
        ("listed", "tool", "role"),
        [
            ("read", "src.items.write", "execute"),
            ("execute", "src.items.list", "read"),
            ("bulk", "src.items.write", "execute"),
            ("execute", "src.items.copy", "bulk"),
        ],
    )
    def test_tool_listed_under_another_role_is_reported(
        self, tmp_path: Path, listed: str, tool: str, role: str
    ) -> None:
        root = write_pack(tmp_path)
        write_skill(root, tools={listed: [{"name": tool}]})
        assert problems_for(root) == [
            f"provider-a/code.item@0.1.0: {tool} has role {role}, listed under {listed}"
        ]

    def test_limit_on_an_argument_the_tool_does_not_take_is_reported(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path)
        grant = {"name": "src.items.list", "constraints": {"colour": {"enum": ["a"]}}}
        write_skill(root, tools={"read": [grant]})
        assert problems_for(root) == [
            "provider-a/code.item@0.1.0: src.items.list limits arguments it does not take: colour"
        ]

    def test_missing_parent_is_reported(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path)
        write_skill(root, front={"parent": "project.project"})
        assert problems_for(root) == [
            "provider-a/code.item@0.1.0: parent project.project is not in the pack"
        ]

    def test_parent_of_another_provider_does_not_count(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path)
        write_skill(root, front={"parent": "project.project"})
        write_skill(root, provider="provider-b", domain="project", name="project")
        assert len(problems_for(root)) == 1

    def test_parent_in_the_pack_is_accepted(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path)
        write_skill(root, front={"parent": "project.project"})
        write_skill(root, domain="project", name="project")
        assert problems_for(root) == []

    def test_fixture_case_argument_the_tool_does_not_take_is_reported(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path)
        case = {
            "tool": "src.items.list",
            "args": {"scope": "scope-a", "colour": "a"},
            "responses": ["list.json"],
            "output": "list.output.json",
        }
        write_skill(root, fixtures={"list.json": {}, "list.output.json": {}}, cases=[case])
        assert problems_for(root) == [
            "provider-a/code.item@0.1.0: fixture case 1 passes arguments "
            "src.items.list does not take: colour"
        ]

    def test_extractor_argument_the_tool_does_not_take_is_reported(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path)
        call = {
            "id": "items",
            "tool": "src.items.list",
            "args": {"scope": "$.scope", "colour": "$.scope"},
            "rows": "$.items",
        }
        write_skill(root, front=EXTRACTOR_FRONT, extract=extractor(calls=[call]))
        assert problems_for(root) == [
            "provider-a/code.item@0.1.0: extractor call items passes arguments "
            "src.items.list does not take: colour"
        ]

    def test_extractor_with_known_arguments_passes(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path)
        write_skill(root, front=EXTRACTOR_FRONT, extract=extractor())
        assert problems_for(root) == []


class TestIndex:
    def pack(self, root: Path) -> Path:
        write_pack(root)
        write_skill(root, domain="code", name="item")
        write_skill(root, domain="code", name="branch")
        write_skill(root, domain="knowledge", name="page")
        write_skill(root, provider="provider-c", domain="code", name="other")
        similarity = {"similarity": {"identity_key": ["name"]}, "extract_mode": None}
        write_skill(
            root,
            provider="provider-b",
            domain="code",
            name="target-item",
            front={**similarity, "unreadable_policy": None},
        )
        return root

    def test_source_lists_the_source_provider_skills_by_domain(self, tmp_path: Path) -> None:
        index = build_skills_index(
            load_skill_pack(self.pack(tmp_path)),
            source_provider="provider-a",
            target_provider="provider-b",
        )
        assert index.source == {"code": ("branch", "item"), "knowledge": ("page",)}

    def test_target_lists_the_target_provider_skills_by_domain(self, tmp_path: Path) -> None:
        index = build_skills_index(
            load_skill_pack(self.pack(tmp_path)),
            source_provider="provider-a",
            target_provider="provider-b",
        )
        assert index.target == {"code": ("target-item",)}

    def test_index_names_the_pack_and_its_hash(self, tmp_path: Path) -> None:
        pack = load_skill_pack(self.pack(tmp_path))
        index = build_skills_index(pack, source_provider="provider-a", target_provider="provider-b")
        assert (index.pack, index.pack_hash) == ("urmp-skills@0.1.0", pack.digest)
        assert (index.source_provider, index.target_provider) == ("provider-a", "provider-b")

    def test_a_target_skill_is_not_offered_as_a_source(self, tmp_path: Path) -> None:
        index = build_skills_index(
            load_skill_pack(self.pack(tmp_path)),
            source_provider="provider-b",
            target_provider="provider-a",
        )
        assert (index.source, index.target) == ({}, {})

    def test_index_does_not_depend_on_pack_order(self, tmp_path: Path) -> None:
        pack = load_skill_pack(self.pack(tmp_path))
        reordered = replace(pack, skills=dict(reversed(list(pack.skills.items()))))
        index = build_skills_index(
            reordered, source_provider="provider-a", target_provider="provider-b"
        )
        assert index.source == {"code": ("branch", "item"), "knowledge": ("page",)}

    def test_provider_with_no_skills_gives_an_empty_side(self, tmp_path: Path) -> None:
        index = build_skills_index(
            load_skill_pack(self.pack(tmp_path)),
            source_provider="provider-a",
            target_provider="provider-z",
        )
        assert index.target == {}


# Bulk calls and volume probes (doc 10, 7.1; ADR-044).
BULK_CALL = {
    "id": "items",
    "tool": "src.items.list",
    "args": {"scope": "$.scope"},
    "rows": "$.items",
    "bulk": "src.items.snapshot",
}
PROBE: dict[str, Any] = {"tool": "src.items.list", "args": {"scope": "$.scope"}, "count": "$.items"}
VOLUME: dict[str, Any] = {
    "probe": PROBE,
    "agentic_max": 10,
    "inline_max": 100,
}
BULK_GRANTS = {"read": [{"name": "src.items.list"}], "bulk": [{"name": "src.items.snapshot"}]}


def bulk_skill(root: Path, call: dict[str, Any] | None = None, **changes: Any) -> None:
    front = {**EXTRACTOR_FRONT, "volume": VOLUME, **changes.pop("front", {})}
    write_skill(
        root,
        front=front,
        extract=extractor(calls=[call or BULK_CALL]),
        tools=changes.pop("tools", BULK_GRANTS),
    )


class TestBulkAndVolume:
    def test_a_bulk_call_and_a_probe_that_fit_the_gateway_pass(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path)
        bulk_skill(root)
        assert problems_for(root) == []

    def test_a_bulk_call_naming_a_read_tool_is_reported(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path)
        bulk_skill(root, {**BULK_CALL, "bulk": "src.items.get"})
        assert problems_for(root) == [
            "provider-a/code.item@0.1.0: extractor call items names src.items.get, which is not "
            "a gateway bulk tool"
        ]

    def test_a_bulk_tool_that_does_not_take_the_calls_arguments_is_reported(
        self, tmp_path: Path
    ) -> None:
        root = write_pack(tmp_path)
        grants = {"read": [{"name": "src.items.list"}], "bulk": [{"name": "src.items.copy"}]}
        bulk_skill(root, {**BULK_CALL, "bulk": "src.items.copy"}, tools=grants)
        assert problems_for(root) == [
            "provider-a/code.item@0.1.0: extractor call items passes arguments src.items.copy "
            "does not take: scope"
        ]

    def test_a_bulk_tool_tools_yaml_does_not_list_is_reported(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path)
        bulk_skill(root, tools={"read": [{"name": "src.items.list"}]})
        assert problems_for(root) == [
            "provider-a/code.item@0.1.0: extractor call items names src.items.snapshot, which "
            "tools.yaml does not list"
        ]

    def test_a_probe_that_is_not_a_read_tool_is_reported(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path)
        probe = {**PROBE, "tool": "src.items.snapshot"}
        bulk_skill(root, front={"volume": {**VOLUME, "probe": probe}})
        assert problems_for(root) == [
            "provider-a/code.item@0.1.0: volume probe src.items.snapshot is not a gateway read tool"
        ]

    def test_a_probe_argument_the_tool_does_not_take_is_reported(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path)
        probe = {**PROBE, "args": {"scope": "$.scope", "colour": "$.scope"}}
        bulk_skill(root, front={"volume": {**VOLUME, "probe": probe}})
        assert problems_for(root) == [
            "provider-a/code.item@0.1.0: volume probe passes arguments src.items.list does not "
            "take: colour"
        ]

    def test_a_bulk_call_reads_its_rows_from_the_items(self, tmp_path: Path) -> None:
        root = write_pack(tmp_path)
        bulk_skill(root, {**BULK_CALL, "rows": "$.value"})
        assert problems_for(root) == [
            "provider-a/code.item@0.1.0: extractor call items names src.items.snapshot, so its "
            "rows must be $.items"
        ]
