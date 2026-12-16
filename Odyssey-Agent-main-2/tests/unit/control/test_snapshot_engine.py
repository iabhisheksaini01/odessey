from dataclasses import replace

import pytest
from extraction_rig import PACK, target_ref
from urmp_contracts.errors import ConfigError
from urmp_contracts.skills import Similarity
from urmp_contracts.target_snapshot import (
    TargetEvidence,
    TargetPick,
    TargetReadPlan,
    plan_problems,
    read_everything,
)
from urmp_control.engines.snapshot import snapshot_entries, target_candidates

pytestmark = pytest.mark.unit

# What the snapshot may read and how it stores each object (doc 10, 9.1; ADR-055).
TEAM, REPO = target_ref("identity.team"), target_ref("code.repo")


def candidates(counts: dict[str, int]) -> TargetEvidence:
    found = target_candidates(PACK.skills.values(), counts, "github")
    return TargetEvidence(tenant="contoso-poc", run_id="run_0007", candidates=tuple(found))


class TestCandidates:
    def test_every_github_target_skill_that_carries_a_type_is_a_candidate(self) -> None:
        found = {c.skill: c for c in candidates({"repository": 3}).candidates}
        assert {c.entity for c in found.values()} == {
            "code.codeowners",
            "code.collaborator",
            "code.repo",
            "code.ruleset",
            "governance.custom-property",
            "identity.invitation",
            "identity.member",
            "identity.team",
            "integrations.webhook",
            "work-tracking.issue-type",
        }
        assert all(skill.startswith("github/") for skill in found)

    def test_a_candidate_is_required_when_the_run_has_a_carried_type(self) -> None:
        found = {c.skill: c for c in candidates({"repository": 3}).candidates}
        assert found[REPO].required
        assert found[REPO].desired == {"repository": 3}
        assert not found[TEAM].required
        assert found[TEAM].desired == {"access_grant": 0, "group": 0, "membership": 0}

    def test_each_candidate_names_its_one_read_tool(self) -> None:
        found = {c.skill: c.tool for c in candidates({}).candidates}
        assert found[TEAM] == "github.teams.list"

    def test_a_source_provider_has_no_candidates(self) -> None:
        assert target_candidates(PACK.skills.values(), {"repository": 1}, "azure-devops") == []


class TestPlan:
    def test_the_fallback_reads_every_candidate(self) -> None:
        evidence = candidates({"repository": 3})
        plan = read_everything(evidence)
        assert plan_problems(plan, evidence) == []
        assert all(p.read for p in plan.picks)

    def test_a_required_candidate_cannot_be_skipped(self) -> None:
        evidence = candidates({"repository": 3})
        picks = [TargetPick(skill=c.skill, read=c.skill != REPO, reason="r")
                 for c in evidence.candidates]  # fmt: skip
        problems = plan_problems(TargetReadPlan(picks=tuple(picks)), evidence)
        assert problems == [f"{REPO} carries types the run has records of; it must be read"]

    def test_an_optional_candidate_may_be_skipped(self) -> None:
        evidence = candidates({"repository": 3})
        picks = [TargetPick(skill=c.skill, read=c.skill != TEAM, reason="r")
                 for c in evidence.candidates]  # fmt: skip
        assert plan_problems(TargetReadPlan(picks=tuple(picks)), evidence) == []

    def test_a_missing_twice_or_unknown_pick_is_a_problem(self) -> None:
        evidence = candidates({})
        first, *_ = evidence.candidates
        picks = (
            TargetPick(skill=first.skill, read=True, reason="r"),
            TargetPick(skill=first.skill, read=True, reason="r"),
            TargetPick(skill="github/code.wiki@0.1.0", read=True, reason="r"),
        )
        problems = plan_problems(TargetReadPlan(picks=picks), evidence)
        assert "github/code.wiki@0.1.0 is not a candidate" in problems
        assert f"{first.skill} is picked more than once" in problems
        assert any(p.startswith("no pick for ") for p in problems)


SPEC = Similarity.model_validate({"identity_key": ["name"], "ignore_fields": ["id"]})


class TestEntries:
    def test_entries_are_keyed_fingerprinted_and_sorted(self) -> None:
        items = [{"name": "b", "id": 2}, {"name": "a", "id": 1}]
        found = snapshot_entries(REPO, "code.repo", items, SPEC)
        assert [e.key for e in found] == ['["a"]', '["b"]']
        assert found[0].item == {"name": "a", "id": 1}
        assert found[0].fingerprint.startswith("sha256:")

    def test_objects_that_share_a_key_are_numbered(self) -> None:
        items = [{"name": "a", "x": 1}, {"name": "a", "x": 2}]
        keys = [e.key for e in snapshot_entries(REPO, "code.repo", items, SPEC)]
        assert keys == ['["a"]', '["a"]#2']

    def test_a_target_skill_needs_exactly_one_read_tool(self) -> None:
        skill = PACK.skills[REPO]
        assert skill.tools is not None
        broken = replace(skill, tools=skill.tools.model_copy(update={"read": ()}))
        with pytest.raises(ConfigError, match="exactly one read tool"):
            target_candidates([broken], {}, "github")
