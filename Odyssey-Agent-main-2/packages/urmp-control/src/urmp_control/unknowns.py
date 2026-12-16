from collections.abc import Sequence

from urmp_contracts.skills import Skill
from urmp_contracts.unknowns import Unknown, unknown_id

from urmp_control.engines.mapping.engine import row_matches
from urmp_control.llm.types import JsonObject

# The unknowns in a skill's stored records (doc 10, 7.4; ADR-050): each record a rule of the
# skill matches, once per rule. Pure, so a retried activity finds the same unknowns.


def find_unknowns(skill: Skill, records: Sequence[JsonObject]) -> list[Unknown]:
    found = [
        Unknown(
            id=unknown_id(str(record["id"]), rule.kind),
            skill=skill.ref,
            kind=rule.kind,
            record_id=str(record["id"]),
            record=dict(record),
            question=rule.question,
        )
        for rule in skill.front_matter.unknowns
        for record in records
        if row_matches(rule.where, record)
    ]
    return sorted(found, key=lambda unknown: (unknown.record_id, unknown.kind))
