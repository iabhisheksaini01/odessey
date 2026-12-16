import json
import os

import pytest
from eval_rig import expected_output, extract_case
from extraction_rig import PACK
from urmp_contracts.skills import EVALS_DIR, EvalCase, Skill
from urmp_control.evals import EVAL_TENANT

pytestmark = pytest.mark.unit

# An entity agent's expected output is what the skill's extractor gives on the same recordings.
# The extractor is held to the recordings by the fixture cases and to the seeded org by the live
# golden test, so an expected file that drifts from it is stale, not a second truth.
CASES = [
    (skill, case)
    for skill in PACK.skills.values()
    if skill.evals is not None and skill.extractor is not None
    for case in skill.evals.cases
]


def test_pack_has_an_eval_set() -> None:
    assert CASES


@pytest.mark.parametrize(("skill", "case"), CASES, ids=[f"{s.ref}:{c.id}" for s, c in CASES])
async def test_expected_output_is_the_extractors_on_the_recordings(
    skill: Skill, case: EvalCase
) -> None:
    dumped = (await extract_case(skill, case)).model_dump(mode="json")
    # After a fixture refresh: URMP_WRITE_EVAL_EXPECTED=1 rewrites the expected outputs, for
    # review in the diff. It never passes a test on its own: the next run checks.
    if os.environ.get("URMP_WRITE_EVAL_EXPECTED") == "1":
        text = json.dumps(dumped, indent=2, ensure_ascii=False) + "\n"
        (skill.folder / EVALS_DIR / case.expected).write_text(text, encoding="utf-8")
        pytest.skip("expected output rewritten; review the diff and run again")
    assert dumped == expected_output(skill, case)


@pytest.mark.parametrize(("skill", "case"), CASES, ids=[f"{s.ref}:{c.id}" for s, c in CASES])
def test_expected_output_has_records_of_the_eval_tenant(skill: Skill, case: EvalCase) -> None:
    expected = expected_output(skill, case)
    assert isinstance(expected, dict)
    records = expected["records"]
    assert isinstance(records, list)
    assert records
    assert all(
        str(r["id"]).startswith(f"ent:{EVAL_TENANT}:") for r in records if isinstance(r, dict)
    )
