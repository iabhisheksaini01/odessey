import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from pack_builder import make_prompt, prompt_text, write_pack, write_prompt
from urmp_contracts.cli import main
from urmp_contracts.errors import ConfigError
from urmp_contracts.prompts import LOCK_FILE, SKILL_OUTPUT, lock_prompts, parse_prompt
from urmp_contracts.skill_pack import load_skill_pack

pytestmark = pytest.mark.unit


def locked_pack(root: Path, version: str = "0.1.0", *prompts: tuple[str, int]) -> Path:
    write_pack(root, version)
    for agent, number in prompts or (("entity_agent", 1),):
        write_prompt(root, agent, number)
    assert lock_prompts(root, version) == []
    return root


def lock(root: Path) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((root / LOCK_FILE).read_text(encoding="utf-8"))
    return loaded


def load_fails(root: Path, match: str) -> None:
    with pytest.raises(ConfigError, match=match):
        load_skill_pack(root)


class TestFrontMatter:
    def test_prompt_holds_its_front_matter_body_and_file_digest(self) -> None:
        text = prompt_text(body="Read the items.\n")
        prompt = parse_prompt(text.encode(), "test")
        assert (prompt.agent, prompt.version, prompt.number) == (
            "entity_agent",
            "entity_agent@1",
            1,
        )
        assert prompt.front_matter.model_aliases == ("fast",)
        assert prompt.front_matter.output_schema == SKILL_OUTPUT
        assert prompt.text == "Read the items.\n"
        assert prompt.digest == f"sha256:{hashlib.sha256(text.encode()).hexdigest()}"

    def test_version_must_be_one_of_the_agents(self) -> None:
        with pytest.raises(ConfigError, match="version must be a version of entity_agent"):
            make_prompt(version="mapping_agent@1")

    @pytest.mark.parametrize("aliases", [[], ["embed"], ["fast", "fast"]])
    def test_model_aliases_are_distinct_chat_aliases(self, aliases: list[str]) -> None:
        with pytest.raises(ConfigError, match="model_aliases"):
            make_prompt(model_aliases=aliases)

    def test_changelog_is_required(self) -> None:
        with pytest.raises(ConfigError, match="changelog"):
            make_prompt(changelog=[])

    @pytest.mark.parametrize("schema", ["", "Mapping Proposal", "mapping_proposal"])
    def test_output_schema_is_skill_or_a_contract_name(self, schema: str) -> None:
        with pytest.raises(ConfigError, match="output_schema"):
            make_prompt(output_schema=schema)

    def test_contract_name_is_an_output_schema(self) -> None:
        assert make_prompt(output_schema="MappingProposal").front_matter.output_schema == (
            "MappingProposal"
        )

    def test_unknown_front_matter_key_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="temperature"):
            make_prompt(temperature=0)

    def test_empty_body_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="no prompt text"):
            make_prompt(body="  \n")


class TestLoad:
    def test_pack_without_prompts_has_none(self, tmp_path: Path) -> None:
        assert dict(load_skill_pack(write_pack(tmp_path)).prompts) == {}

    def test_prompts_are_keyed_by_version(self, tmp_path: Path) -> None:
        root = locked_pack(tmp_path, "0.1.0", ("entity_agent", 1), ("entity_agent", 2))
        assert sorted(load_skill_pack(root).prompts) == ["entity_agent@1", "entity_agent@2"]

    @pytest.mark.parametrize(
        "relative",
        [
            "prompts/v1.md",
            "prompts/entity_agent/latest.md",
            "prompts/entity_agent/v01.md",
            "prompts/entity_agent/old/v1.md",
        ],
    )
    def test_prompt_outside_agent_version_files_is_refused(
        self, tmp_path: Path, relative: str
    ) -> None:
        root = locked_pack(tmp_path)
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(prompt_text(), encoding="utf-8")
        load_fails(root, f"{relative}: a prompt belongs in prompts/{{agent}}/v{{n}}.md")

    def test_agent_must_be_the_folder_name(self, tmp_path: Path) -> None:
        write_pack(tmp_path)
        path = tmp_path / "prompts" / "other_agent" / "v1.md"
        path.parent.mkdir(parents=True)
        path.write_text(prompt_text(), encoding="utf-8")
        load_fails(tmp_path, "agent must be the folder name other_agent")

    def test_version_must_be_the_file_number(self, tmp_path: Path) -> None:
        write_pack(tmp_path)
        write_prompt(tmp_path, number=2, front={"version": "entity_agent@1"})
        load_fails(tmp_path, "version must be entity_agent@2, as the file name says")

    def test_unlocked_prompt_is_refused(self, tmp_path: Path) -> None:
        root = locked_pack(tmp_path)
        write_prompt(root, number=2)
        load_fails(root, "entity_agent@2 is not in prompts/lock.json; run urmp-contracts lock")

    def test_prompts_without_a_lock_are_refused(self, tmp_path: Path) -> None:
        write_prompt(write_pack(tmp_path))
        load_fails(tmp_path, "entity_agent@1 is not in prompts/lock.json")

    def test_malformed_lock_is_refused(self, tmp_path: Path) -> None:
        root = locked_pack(tmp_path)
        (root / LOCK_FILE).write_text('{"entity_agent@1": {"pack": "1"}}', encoding="utf-8")
        load_fails(root, "prompts/lock.json")


class TestLock:
    def test_lock_records_each_prompts_digest_and_pack_version(self, tmp_path: Path) -> None:
        root = locked_pack(tmp_path, "0.3.0")
        prompt = load_skill_pack(root).prompts["entity_agent@1"]
        assert lock(root) == {"entity_agent@1": {"pack": "0.3.0", "sha256": prompt.digest}}

    def test_prompt_changed_in_the_pack_version_it_was_locked_in_needs_a_relock(
        self, tmp_path: Path
    ) -> None:
        root = locked_pack(tmp_path)
        write_prompt(root, body="Changed.\n")
        load_fails(root, "entity_agent@1 changed since it was locked; run urmp-contracts lock")
        assert lock_prompts(root, "0.1.0") == []
        assert load_skill_pack(root).prompts["entity_agent@1"].text == "Changed.\n"

    def test_prompt_released_in_an_earlier_pack_cannot_change(self, tmp_path: Path) -> None:
        root = locked_pack(tmp_path)
        write_pack(root, "0.2.0")
        write_prompt(root, body="Changed.\n")
        before = lock(root)
        message = "entity_agent@1 was released in pack 0.1.0 and cannot change; add a new version"
        load_fails(root, message)
        assert lock_prompts(root, "0.2.0") == [message]
        assert lock(root) == before

    def test_released_prompt_cannot_be_removed(self, tmp_path: Path) -> None:
        root = locked_pack(tmp_path)
        write_pack(root, "0.2.0")
        (root / "prompts" / "entity_agent" / "v1.md").unlink()
        message = "entity_agent@1 was released in pack 0.1.0; its file must stay"
        load_fails(root, message)
        assert lock_prompts(root, "0.2.0") == [message]

    def test_unreleased_prompt_removed_leaves_the_lock_on_relock(self, tmp_path: Path) -> None:
        root = locked_pack(tmp_path, "0.1.0", ("entity_agent", 1), ("entity_agent", 2))
        (root / "prompts" / "entity_agent" / "v2.md").unlink()
        load_fails(root, "entity_agent@2 is locked but has no file; run urmp-contracts lock")
        assert lock_prompts(root, "0.1.0") == []
        assert list(lock(root)) == ["entity_agent@1"]

    def test_new_version_is_locked_in_the_current_pack(self, tmp_path: Path) -> None:
        root = locked_pack(tmp_path)
        write_pack(root, "0.2.0")
        write_prompt(root, number=2)
        assert lock_prompts(root, "0.2.0") == []
        assert {v: e["pack"] for v, e in lock(root).items()} == {
            "entity_agent@1": "0.1.0",
            "entity_agent@2": "0.2.0",
        }

    def test_lock_from_a_later_pack_version_is_refused(self, tmp_path: Path) -> None:
        root = locked_pack(tmp_path, "0.2.0")
        write_pack(root, "0.1.0")
        load_fails(root, "entity_agent@1 is locked in pack 0.2.0, after VERSION 0.1.0")

    def test_relock_of_a_current_lock_changes_nothing(self, tmp_path: Path) -> None:
        root = locked_pack(tmp_path)
        before = (root / LOCK_FILE).read_bytes()
        assert lock_prompts(root, "0.1.0") == []
        assert (root / LOCK_FILE).read_bytes() == before

    def test_bad_prompt_file_is_reported_and_nothing_is_locked(self, tmp_path: Path) -> None:
        write_pack(tmp_path)
        write_prompt(tmp_path, front={"changelog": []})
        (problem,) = lock_prompts(tmp_path, "0.1.0")
        assert "prompts/entity_agent/v1.md" in problem
        assert not (tmp_path / LOCK_FILE).exists()


class TestCli:
    def test_cli_locks_the_pack_prompts(self, tmp_path: Path) -> None:
        write_prompt(write_pack(tmp_path, "0.4.0"))
        assert main(["lock-prompts", "--skills", str(tmp_path)]) == 0
        assert lock(tmp_path)["entity_agent@1"]["pack"] == "0.4.0"

    def test_cli_reports_a_released_prompt_that_changed(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = locked_pack(tmp_path)
        write_pack(root, "0.2.0")
        write_prompt(root, body="Changed.\n")
        assert main(["lock-prompts", "--skills", str(root)]) == 1
        assert "cannot change" in capsys.readouterr().err
