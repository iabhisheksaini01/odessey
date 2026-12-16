from dataclasses import replace

import pytest
from extraction_rig import REPO_SKILL
from pydantic import JsonValue
from urmp_contracts.skills import ExtractMode, Skill, SkillVolume, VolumeProbe
from urmp_control.engines.extraction_modes import ModeChoice, choose_mode, probe_count

pytestmark = pytest.mark.unit

# The volume rule of doc 10, 7.1 (ADR-044): the agent's mode stands when the skill supports it
# and the volume allows it; otherwise the rule picks, and says why.
VOLUME = SkillVolume(
    probe=VolumeProbe(tool="ado.git.list_repos", args={"project": "$.project"}, count="$.items"),
    agentic_max=10,
    inline_max=100,
)


def skill(modes: set[ExtractMode], volume: SkillVolume | None = VOLUME) -> Skill:
    front = REPO_SKILL.front_matter.model_copy(update={"volume": volume})
    assert REPO_SKILL.extractor is not None
    calls = tuple(
        call.model_copy(
            update={
                "bulk": "bulk.code.repos.snapshot"
                if ExtractMode.BULK in modes and call.id == "repos"
                else None
            }
        )
        for call in REPO_SKILL.extractor.calls
    )
    extractor = REPO_SKILL.extractor.model_copy(update={"calls": calls})
    evals = REPO_SKILL.evals if ExtractMode.AGENTIC in modes else None
    return replace(REPO_SKILL, front_matter=front, extractor=extractor, evals=evals)


def reason(chosen: ModeChoice) -> str:
    assert chosen.reason is not None
    return chosen.reason


ALL = skill({ExtractMode.DETERMINISTIC, ExtractMode.AGENTIC, ExtractMode.BULK})
NO_BULK = skill({ExtractMode.DETERMINISTIC, ExtractMode.AGENTIC})


def test_the_skill_reports_the_modes_it_supports() -> None:
    assert ALL.modes() == {ExtractMode.DETERMINISTIC, ExtractMode.AGENTIC, ExtractMode.BULK}
    assert skill({ExtractMode.DETERMINISTIC}).modes() == {ExtractMode.DETERMINISTIC}


def test_the_agents_mode_stands_within_the_limits() -> None:
    chosen = choose_mode(ALL, "agentic", 5, "few repositories")
    assert (chosen.mode, chosen.source, chosen.reason) == ("agentic", "agent", "few repositories")


def test_past_agentic_max_the_agent_is_overridden_to_the_declared_mode() -> None:
    chosen = choose_mode(ALL, "agentic", 50, "the agent's reason")
    assert (chosen.mode, chosen.source) == ("deterministic", "rule")
    assert "50" in reason(chosen)
    assert "agentic_max 10" in reason(chosen)


def test_past_inline_max_only_bulk_runs() -> None:
    chosen = choose_mode(ALL, "deterministic", 5000, "the agent's reason")
    assert (chosen.mode, chosen.source) == ("bulk", "rule")
    assert "inline_max 100" in reason(chosen)


def test_past_inline_max_without_bulk_runs_inline_and_says_so() -> None:
    chosen = choose_mode(NO_BULK, "deterministic", 5000, "r")
    assert (chosen.mode, chosen.source) == ("deterministic", "rule")
    assert "no bulk mode" in reason(chosen)


def test_bulk_within_the_limits_stands_when_the_agent_picks_it() -> None:
    assert choose_mode(ALL, "bulk", 5, "r").mode == "bulk"


def test_a_mode_the_skill_does_not_support_is_overridden() -> None:
    chosen = choose_mode(NO_BULK, "bulk", 5, "r")
    assert (chosen.mode, chosen.source) == ("deterministic", "rule")
    assert "does not support bulk" in reason(chosen)


def test_without_a_proposal_the_declared_mode_runs() -> None:
    chosen = choose_mode(ALL, None, 5, None)
    assert (chosen.mode, chosen.source) == ("deterministic", "declared")


def test_without_a_proposal_the_rule_still_applies() -> None:
    chosen = choose_mode(ALL, None, 5000, None)
    assert (chosen.mode, chosen.source) == ("bulk", "rule")


def test_an_unknown_volume_leaves_the_agents_mode() -> None:
    assert choose_mode(ALL, "agentic", None, "r").mode == "agentic"


def test_a_skill_without_volume_limits_takes_any_supported_mode() -> None:
    unlimited = skill({ExtractMode.DETERMINISTIC, ExtractMode.AGENTIC}, volume=None)
    assert choose_mode(unlimited, "agentic", 10_000, "r").mode == "agentic"


@pytest.mark.parametrize(
    ("data", "count"),
    [({"items": [{}, {}, {}]}, 3), ({"items": []}, 0), ({"items": 42}, 42)],
)
def test_the_probe_counts_a_list_or_reads_a_number(data: JsonValue, count: int) -> None:
    assert probe_count(VOLUME, data) == count


@pytest.mark.parametrize("data", [{"items": "many"}, {"other": 1}, {"items": -1}, {"items": True}])
def test_a_probe_answer_without_a_count_gives_none(data: JsonValue) -> None:
    assert probe_count(VOLUME, data) is None


def test_a_declared_mode_the_skill_cannot_run_is_replaced_and_flagged() -> None:
    declares_bulk = replace(
        NO_BULK,
        front_matter=NO_BULK.front_matter.model_copy(update={"extract_mode": ExtractMode.BULK}),
    )
    chosen = choose_mode(declares_bulk, None, 5, None)
    assert (chosen.mode, chosen.source) == ("deterministic", "rule")
    assert reason(chosen) == "the skill declares bulk, which it cannot run"
