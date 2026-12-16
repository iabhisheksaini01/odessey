from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, JsonValue
from urmp_contracts.errors import (
    ConfigError,
    ExtractionFailedError,
    LlmUnavailableError,
    SecretNotFoundError,
)
from urmp_control.agents.template import AgentResult
from urmp_control.evals import EvalTask, FieldScore, field_score, grade_case, run_agent_evals

pytestmark = pytest.mark.unit


class Out(BaseModel):
    model_config = ConfigDict(extra="forbid")
    records: list[dict[str, JsonValue]]


def result(records: list[dict[str, JsonValue]], source: str = "agent") -> AgentResult:
    return AgentResult(
        output=Out(records=records),
        source=source,  # type: ignore[arg-type]
        fallback_reason="LLM_BLOCKED: no" if source == "fallback" else None,
        steps=1,
        tool_calls=0,
        prompt_version="entity_agent@1",
        model_alias="fast",
    )


A: dict[str, JsonValue] = {"id": "a", "name": "web", "size": 1}
B: dict[str, JsonValue] = {"id": "b", "name": "api", "size": 2}
EXPECTED: JsonValue = {"records": [A, B]}


class TestFieldScore:
    def test_identical_output_matches_every_field(self) -> None:
        assert field_score(EXPECTED, EXPECTED) == FieldScore(matched=6, total=6)

    def test_records_are_matched_by_id_not_position(self) -> None:
        assert field_score({"records": [B, A]}, EXPECTED) == FieldScore(6, 6)

    def test_wrong_value_misses_that_field_only(self) -> None:
        assert field_score({"records": [A, {**B, "size": 3}]}, EXPECTED) == FieldScore(5, 6)

    def test_missing_record_misses_its_fields(self) -> None:
        assert field_score({"records": [A]}, EXPECTED) == FieldScore(3, 6)

    def test_invented_record_counts_against_the_score(self) -> None:
        extra: dict[str, JsonValue] = {"id": "c", "name": "x", "size": 0}
        assert field_score({"records": [A, B, extra]}, EXPECTED) == FieldScore(6, 9)

    def test_invented_field_counts_against_the_score(self) -> None:
        assert field_score({"records": [A, {**B, "x": 1}]}, EXPECTED) == FieldScore(6, 7)

    def test_lists_without_unique_ids_are_matched_by_position(self) -> None:
        assert field_score({"tags": ["b", "a"]}, {"tags": ["a", "b"]}) == FieldScore(0, 2)
        dup: JsonValue = {"records": [A, A]}
        assert field_score(dup, dup) == FieldScore(6, 6)

    def test_empty_containers_are_fields(self) -> None:
        assert field_score({"records": []}, {"records": []}) == FieldScore(1, 1)
        assert field_score({"records": [A]}, {"records": []}) == FieldScore(0, 4)
        assert field_score({"meta": {}}, {"meta": {}}) == FieldScore(1, 1)
        assert field_score({"meta": {"x": 1}}, {"meta": {}}) == FieldScore(0, 2)

    def test_accuracy_of_nothing_to_compare_is_one(self) -> None:
        assert FieldScore(0, 0).accuracy == 1.0
        assert FieldScore(5, 6).accuracy == 5 / 6


class TestGradeCase:
    def test_agent_submission_is_valid_and_scored(self) -> None:
        graded = grade_case("c1", result([A, B]), EXPECTED)
        assert (graded.case, graded.valid, graded.score, graded.reason) == (
            "c1",
            True,
            FieldScore(6, 6),
            None,
        )

    def test_fallback_output_is_not_the_agents_and_scores_nothing(self) -> None:
        graded = grade_case("c1", result([A, B], source="fallback"), EXPECTED)
        assert (graded.valid, graded.score, graded.reason) == (
            False,
            FieldScore(0, 6),
            "LLM_BLOCKED: no",
        )


async def run(outcomes: dict[str, AgentResult | Exception], gate: float = 0.9) -> Any:
    async def run_case(task: EvalTask) -> AgentResult:
        outcome = outcomes[task.id]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    tasks = [EvalTask(case, EXPECTED) for case in outcomes]
    return await run_agent_evals("entity_agent", tasks, run_case, min_field_accuracy=gate)


class TestGate:
    async def test_every_case_valid_and_accurate_passes(self) -> None:
        report = await run({"c1": result([A, B]), "c2": result([B, A])})
        assert (report.agent, report.schema_validity, report.field_accuracy) == (
            "entity_agent",
            1.0,
            1.0,
        )
        assert (report.passed, report.problems()) == (True, [])

    async def test_one_fallback_fails_the_gate_whatever_the_accuracy(self) -> None:
        report = await run({"c1": result([A, B]), "c2": result([A, B], "fallback")}, gate=0.0)
        assert (report.schema_validity, report.passed) == (0.5, False)
        assert report.problems() == ["c2: no valid agent output (LLM_BLOCKED: no)"]

    async def test_accuracy_is_pooled_over_fields_of_every_case(self) -> None:
        report = await run({"c1": result([A, B]), "c2": result([A])})
        assert report.field_accuracy == 9 / 12
        assert report.passed is False
        assert report.problems() == [
            "c2: 3 of 6 fields match",
            "field accuracy 0.750 is under the gate 0.900",
        ]

    async def test_accuracy_at_the_gate_passes(self) -> None:
        report = await run({"c1": result([A, B]), "c2": result([A])}, gate=0.75)
        assert report.passed is True

    async def test_agent_error_fails_its_case(self) -> None:
        report = await run({"c1": ExtractionFailedError("x: NOT_FOUND")})
        assert report.problems() == [
            "c1: no valid agent output (EXTRACTION_FAILED: x: NOT_FOUND)",
            "field accuracy 0.000 is under the gate 0.900",
        ]

    @pytest.mark.parametrize(
        "error",
        [LlmUnavailableError("down"), ConfigError("bad"), SecretNotFoundError("no key")],
        ids=["outage", "config", "missing-key"],
    )
    async def test_outage_or_broken_setup_stops_the_run(self, error: Exception) -> None:
        with pytest.raises(type(error)):
            await run({"c1": error})

    async def test_empty_eval_set_is_a_config_error(self) -> None:
        with pytest.raises(ConfigError, match="entity_agent has no eval cases"):
            await run({})
