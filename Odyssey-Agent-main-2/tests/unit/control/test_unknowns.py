from dataclasses import replace
from typing import Any

import pytest
from extraction_rig import REPO_SKILL
from urmp_contracts.unknowns import UnknownRule, unknown_id
from urmp_control.unknowns import find_unknowns

pytestmark = pytest.mark.unit

# Doc 10, 7.4 (ADR-050): a skill's unknown rules over its stored records.
RULE = UnknownRule(
    kind="status-producer",
    where={"$.rule.kind": "external_status"},
    question="Which service posts this status?",
)
SKILL = replace(
    REPO_SKILL, front_matter=REPO_SKILL.front_matter.model_copy(update={"unknowns": (RULE,)})
)


def record(n: int, kind: str) -> dict[str, Any]:
    return {"id": f"ent:contoso-poc:azure-devops:project-a:policy:{n}", "rule": {"kind": kind}}


def test_records_a_rule_matches_are_unknown() -> None:
    records = [record(1, "required_approvals"), record(2, "external_status")]
    (found,) = find_unknowns(SKILL, records)
    assert (found.record_id, found.kind, found.skill) == (records[1]["id"], RULE.kind, SKILL.ref)
    assert found.id == unknown_id(records[1]["id"], RULE.kind)
    assert (found.record, found.question) == (records[1], RULE.question)


def test_a_skill_without_rules_finds_nothing() -> None:
    assert find_unknowns(REPO_SKILL, [record(1, "external_status")]) == []


def test_unknowns_come_in_record_id_order() -> None:
    records = [record(9, "external_status"), record(1, "external_status")]
    assert [u.record_id for u in find_unknowns(SKILL, records)] == sorted(r["id"] for r in records)
