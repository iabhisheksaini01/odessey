from pathlib import Path
from typing import Any

import pytest
from mapping_harness import SKILLS_DIR
from pack_builder import write_pack, write_prompt
from urmp_contracts.errors import ConfigError
from urmp_contracts.prompts import SKILL_OUTPUT, lock_prompts
from urmp_contracts.skill_pack import SkillPack, load_skill_pack
from urmp_control.agents.catalog import CATALOG, AgentStatus, catalog_entry
from urmp_control.agents.domain_supervisor import DOMAIN_SUPERVISOR
from urmp_control.agents.entity import ENTITY_AGENT
from urmp_control.agents.identity import IDENTITY_AGENT
from urmp_control.agents.investigator import UNKNOWN_INVESTIGATOR
from urmp_control.agents.mapping import MAPPING_AGENT
from urmp_control.agents.plan_reviewer import PLAN_REVIEWER
from urmp_control.agents.prompts import check_prompts, get_prompt
from urmp_control.agents.scenario_writer import SCENARIO_WRITER
from urmp_control.agents.target_supervisor import TARGET_SUPERVISOR
from urmp_control.agents.topology import TOPOLOGY_AGENT
from urmp_control.discovery import ORG_SUPERVISOR

pytestmark = pytest.mark.unit

PACK = load_skill_pack(SKILLS_DIR)
OTHER_ALIAS = "reasoning" if catalog_entry(ENTITY_AGENT).model_alias == "fast" else "fast"
# Every built agent needs a prompt; the check tests add valid ones for the summary agents.
TOPOLOGY = (
    TOPOLOGY_AGENT,
    1,
    {
        "model_aliases": [catalog_entry(TOPOLOGY_AGENT).model_alias],
        "output_schema": "TopologyProposal",
    },
)
ORG = (
    ORG_SUPERVISOR,
    1,
    {
        "model_aliases": [catalog_entry(ORG_SUPERVISOR).model_alias],
        "output_schema": "OrgProposal",
    },
)
SUPERVISOR = (
    DOMAIN_SUPERVISOR,
    1,
    {
        "model_aliases": [catalog_entry(DOMAIN_SUPERVISOR).model_alias],
        "output_schema": "ModeProposal",
    },
)

INVESTIGATOR = (
    UNKNOWN_INVESTIGATOR,
    1,
    {
        "model_aliases": [catalog_entry(UNKNOWN_INVESTIGATOR).model_alias],
        "output_schema": "UnknownFinding",
    },
)

MAPPING = (
    MAPPING_AGENT,
    1,
    {
        "model_aliases": [catalog_entry(MAPPING_AGENT).model_alias],
        "output_schema": "MappingProposal",
    },
)

IDENTITY = (
    IDENTITY_AGENT,
    1,
    {
        "model_aliases": [catalog_entry(IDENTITY_AGENT).model_alias],
        "output_schema": "IdentityProposal",
    },
)

TARGET = (
    TARGET_SUPERVISOR,
    1,
    {
        "model_aliases": [catalog_entry(TARGET_SUPERVISOR).model_alias],
        "output_schema": "TargetReadPlan",
    },
)

REVIEWER = (
    PLAN_REVIEWER,
    1,
    {
        "model_aliases": [catalog_entry(PLAN_REVIEWER).model_alias],
        "output_schema": "PlanReview",
    },
)

SCENARIOS = (
    SCENARIO_WRITER,
    1,
    {
        "model_aliases": [catalog_entry(SCENARIO_WRITER).model_alias],
        "output_schema": "ScenarioDraft",
    },
)
SUMMARY = (
    ORG, TOPOLOGY, SUPERVISOR, INVESTIGATOR, IDENTITY, MAPPING, TARGET, REVIEWER, SCENARIOS,
)  # fmt: skip


def pack(root: Path, *prompts: tuple[str, int, dict[str, Any]]) -> SkillPack:
    write_pack(root)
    for agent, number, front in prompts:
        write_prompt(root, agent, number, front=front)
    assert lock_prompts(root, "0.1.0") == []
    return load_skill_pack(root)


class TestRealPack:
    def test_pack_prompts_agree_with_the_catalog(self) -> None:
        assert check_prompts(PACK) == []

    def test_every_built_agent_has_a_prompt(self) -> None:
        for entry in CATALOG.values():
            if entry.status is AgentStatus.BUILT:
                prompt = get_prompt(PACK, entry.agent)
                assert entry.model_alias in prompt.front_matter.model_aliases

    def test_entity_agent_returns_the_skills_output(self) -> None:
        assert get_prompt(PACK, ENTITY_AGENT).front_matter.output_schema == SKILL_OUTPUT


class TestGetPrompt:
    def test_latest_version_by_number(self, tmp_path: Path) -> None:
        loaded = pack(tmp_path, (ENTITY_AGENT, 2, {}), (ENTITY_AGENT, 10, {}))
        assert get_prompt(loaded, ENTITY_AGENT).version == f"{ENTITY_AGENT}@10"

    def test_pinned_version(self, tmp_path: Path) -> None:
        loaded = pack(tmp_path, (ENTITY_AGENT, 1, {}), (ENTITY_AGENT, 2, {}))
        assert get_prompt(loaded, ENTITY_AGENT, f"{ENTITY_AGENT}@1").number == 1

    def test_missing_version_is_a_config_error(self, tmp_path: Path) -> None:
        loaded = pack(tmp_path, (ENTITY_AGENT, 1, {}))
        with pytest.raises(ConfigError, match=f"has no prompt {ENTITY_AGENT}@3 for"):
            get_prompt(loaded, ENTITY_AGENT, f"{ENTITY_AGENT}@3")

    def test_version_of_another_agent_is_a_config_error(self, tmp_path: Path) -> None:
        loaded = pack(tmp_path, (ENTITY_AGENT, 1, {}), ("mapping_agent", 1, {}))
        with pytest.raises(ConfigError, match=f"has no prompt mapping_agent@1 for {ENTITY_AGENT}"):
            get_prompt(loaded, ENTITY_AGENT, "mapping_agent@1")

    def test_agent_without_a_prompt_is_a_config_error(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match=f"has no prompt for {ENTITY_AGENT}"):
            get_prompt(pack(tmp_path), ENTITY_AGENT)

    def test_agent_outside_the_catalog_is_a_config_error(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="other_agent is not in the agent catalog"):
            get_prompt(pack(tmp_path), "other_agent")

    def test_prompt_not_written_for_the_catalog_alias_is_refused(self, tmp_path: Path) -> None:
        loaded = pack(tmp_path, (ENTITY_AGENT, 1, {"model_aliases": [OTHER_ALIAS]}))
        with pytest.raises(ConfigError, match=f"the catalog runs {ENTITY_AGENT} on"):
            get_prompt(loaded, ENTITY_AGENT)


class TestCheckPrompts:
    def test_prompt_for_an_agent_outside_the_catalog(self, tmp_path: Path) -> None:
        loaded = pack(tmp_path, *SUMMARY, (ENTITY_AGENT, 1, {}), ("other_agent", 1, {}))
        assert check_prompts(loaded) == ["other_agent@1: other_agent is not in the agent catalog"]

    def test_prompt_for_another_model_alias(self, tmp_path: Path) -> None:
        loaded = pack(tmp_path, *SUMMARY, (ENTITY_AGENT, 1, {"model_aliases": [OTHER_ALIAS]}))
        alias = catalog_entry(ENTITY_AGENT).model_alias
        assert check_prompts(loaded) == [
            f"{ENTITY_AGENT}@1: written for {OTHER_ALIAS}; the catalog runs {ENTITY_AGENT} on "
            f"{alias}"
        ]

    def test_prompt_for_another_output(self, tmp_path: Path) -> None:
        loaded = pack(tmp_path, *SUMMARY, (ENTITY_AGENT, 1, {"output_schema": "MappingProposal"}))
        assert check_prompts(loaded) == [
            f"{ENTITY_AGENT}@1: returns MappingProposal; the catalog says {ENTITY_AGENT} returns "
            f"{SKILL_OUTPUT}"
        ]

    def test_older_versions_are_checked_too(self, tmp_path: Path) -> None:
        loaded = pack(
            tmp_path,
            *SUMMARY,
            (ENTITY_AGENT, 1, {"output_schema": "MappingProposal"}),
            (ENTITY_AGENT, 2, {}),
        )
        assert [p.split(":")[0] for p in check_prompts(loaded)] == [f"{ENTITY_AGENT}@1"]

    def test_built_agent_without_a_prompt(self, tmp_path: Path) -> None:
        assert check_prompts(pack(tmp_path)) == [
            f"{ORG_SUPERVISOR} is built but the pack has no prompt for it",
            f"{TOPOLOGY_AGENT} is built but the pack has no prompt for it",
            f"{DOMAIN_SUPERVISOR} is built but the pack has no prompt for it",
            f"{ENTITY_AGENT} is built but the pack has no prompt for it",
            f"{UNKNOWN_INVESTIGATOR} is built but the pack has no prompt for it",
            f"{IDENTITY_AGENT} is built but the pack has no prompt for it",
            f"{MAPPING_AGENT} is built but the pack has no prompt for it",
            f"{TARGET_SUPERVISOR} is built but the pack has no prompt for it",
            f"{PLAN_REVIEWER} is built but the pack has no prompt for it",
            f"{SCENARIO_WRITER} is built but the pack has no prompt for it",
        ]
