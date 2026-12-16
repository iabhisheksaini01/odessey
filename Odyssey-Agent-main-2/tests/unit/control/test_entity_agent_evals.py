import copy
from typing import Any

import pytest
from eval_rig import SkillRecordings, eval_case, eval_tasks, run_entity_case
from extraction_rig import REPO_SKILL
from llm_fakes import Scripted, said, submit
from llm_fakes import gateway as llm_gateway
from urmp_control.evals import EvalTask, run_agent_evals
from urmp_control.llm.types import ToolCall, ToolReply

pytestmark = pytest.mark.unit

# The harness end to end on the repo skill's real eval set: real gateway, real ADO tools, the
# skill's recordings and the pack's prompt. Only the model is scripted, so these tests check the
# harness and the gate, not a model.
assert REPO_SKILL.evals is not None
EVALS = REPO_SKILL.evals
TASKS = eval_tasks(REPO_SKILL)


def reads(scope: dict[str, str]) -> Any:
    return said(
        ToolCall(name="ado-git-list_repos", arguments=dict(scope), id="t1"),
        ToolCall(name="ado-wiki-list_wikis", arguments=dict(scope), id="t2"),
    )


def changed(expected: Any) -> Any:
    edited = copy.deepcopy(expected)
    edited["records"][0]["name"] = "renamed"
    return edited


async def evaluate(answer: Any) -> Any:
    providers: dict[str, Scripted] = {}

    async def run_case(task: EvalTask) -> Any:
        case = eval_case(REPO_SKILL, task.id)
        providers[task.id] = provider = answer(case, task.expected)
        return await run_entity_case(
            REPO_SKILL, case, llm_gateway(provider), run_id=f"run_eval{len(providers)}"
        )

    report = await run_agent_evals(
        "entity_agent", TASKS, run_case, min_field_accuracy=EVALS.min_field_accuracy
    )
    return report, providers


async def test_agent_that_submits_the_expected_records_passes_the_gate() -> None:
    report, providers = await evaluate(
        lambda case, expected: Scripted(reads(case.scope), said(submit(expected)))
    )
    assert (report.schema_validity, report.field_accuracy, report.passed) == (1.0, 1.0, True)
    replies = providers[TASKS[0].id].calls[1][1].messages[-1].blocks
    assert [r.content["status"] for r in replies if isinstance(r, ToolReply)] == ["ok", "ok"]


async def test_one_wrong_field_per_case_is_scored_field_by_field() -> None:
    report, _ = await evaluate(
        lambda case, expected: Scripted(reads(case.scope), said(submit(changed(expected))))
    )
    assert report.schema_validity == 1.0
    assert all(c.score.matched == c.score.total - 1 for c in report.cases)


async def test_invalid_submissions_fall_back_and_fail_the_gate() -> None:
    report, _ = await evaluate(
        lambda case, expected: Scripted(said(submit({"records": "x"})), said(submit({}, "c2")))
    )
    assert (report.schema_validity, report.passed) == (0.0, False)
    assert all("submit_result" in str(c.reason) for c in report.cases)


async def test_unrecorded_request_reaches_the_agent_as_not_found() -> None:
    case = eval_case(REPO_SKILL, TASKS[0].id)
    recordings = SkillRecordings(REPO_SKILL)
    missing = ToolCall(
        name="ado-git-get_repository",
        arguments={**case.scope, "repository": "never-recorded"},
        id="t1",
    )
    expected = TASKS[0].expected
    assert isinstance(expected, dict)
    provider = Scripted(said(missing), said(submit(expected)))
    result = await run_entity_case(
        REPO_SKILL, case, llm_gateway(provider), run_id="run_eval1", recordings=recordings
    )
    (reply,) = provider.calls[1][1].messages[-1].blocks
    assert isinstance(reply, ToolReply)
    assert (reply.content["status"], result.source) == ("error", "agent")
    error = reply.content["error"]
    assert isinstance(error, dict)
    assert error["code"] == "NOT_FOUND"
    assert recordings.unrecorded
