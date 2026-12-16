from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from pydantic import JsonValue
from urmp_contracts.errors import ConfigError, ExtractionFailedError

from urmp_control.agents.template import AgentResult

# The agent eval harness (doc 10, 4.6; ADR-034): grade each case's output against its expected
# output field by field, then gate the agent on schema validity (every case) and pooled field
# accuracy. Eval sets live in the skill pack; this module knows nothing of providers or models.

# Expected outputs hold entity ids, which carry a tenant, so every eval runs as this tenant.
EVAL_TENANT = "eval"

Path = tuple[str | int, ...]


@dataclass(frozen=True, slots=True)
class FieldScore:
    matched: int
    total: int

    @property
    def accuracy(self) -> float:
        return self.matched / self.total if self.total else 1.0


def _keyed(items: list[JsonValue]) -> dict[str, JsonValue] | None:
    ids = [item.get("id") if isinstance(item, dict) else None for item in items]
    if not items or not all(isinstance(i, str) for i in ids) or len(set(ids)) != len(ids):
        return None
    return {f"id={i}": item for i, item in zip(ids, items, strict=True)}


# Leaf paths and values. Lists of objects with unique ids are keyed by id, so record order does
# not matter; other lists by position. An empty object or list is a leaf of its own.
def _leaves(value: JsonValue, path: Path = ()) -> dict[Path, JsonValue]:
    if isinstance(value, dict) and value:
        children: dict[str, JsonValue] | list[JsonValue] = value
    elif isinstance(value, list) and value:
        children = _keyed(value) or value
    else:
        return {path: value}
    pairs = children.items() if isinstance(children, dict) else enumerate(children)
    found: dict[Path, JsonValue] = {}
    for key, child in pairs:
        found.update(_leaves(child, (*path, key)))
    return found


# A field missing from the output, a field the output invented and a wrong value each count
# once against the score.
def field_score(actual: JsonValue, expected: JsonValue) -> FieldScore:
    got, want = _leaves(actual), _leaves(expected)
    matched = sum(1 for path, value in want.items() if path in got and got[path] == value)
    return FieldScore(matched=matched, total=len(got.keys() | want.keys()))


@dataclass(frozen=True, slots=True)
class CaseResult:
    case: str
    valid: bool
    score: FieldScore
    reason: str | None


# Only the agent's own accepted submission is graded: a fallback output is the extractor's work.
def grade_case(case: str, result: AgentResult, expected: JsonValue) -> CaseResult:
    if result.source != "agent":
        return CaseResult(
            case, False, FieldScore(0, len(_leaves(expected))), result.fallback_reason
        )
    actual: JsonValue = result.output.model_dump(mode="json")
    return CaseResult(case, True, field_score(actual, expected), None)


@dataclass(frozen=True, slots=True)
class EvalTask:
    id: str
    expected: JsonValue


@dataclass(frozen=True, slots=True)
class EvalReport:
    agent: str
    cases: tuple[CaseResult, ...]
    min_field_accuracy: float

    @property
    def schema_validity(self) -> float:
        return sum(1 for case in self.cases if case.valid) / len(self.cases)

    @property
    def field_accuracy(self) -> float:
        matched = sum(case.score.matched for case in self.cases)
        total = sum(case.score.total for case in self.cases)
        return FieldScore(matched, total).accuracy

    @property
    def passed(self) -> bool:
        return self.schema_validity == 1.0 and self.field_accuracy >= self.min_field_accuracy

    def problems(self) -> list[str]:
        found = [
            f"{case.case}: no valid agent output ({case.reason})"
            if not case.valid
            else f"{case.case}: {case.score.matched} of {case.score.total} fields match"
            for case in self.cases
            if not case.valid or case.score.matched < case.score.total
        ]
        if self.field_accuracy < self.min_field_accuracy:
            found.append(
                f"field accuracy {self.field_accuracy:.3f} is under the gate "
                f"{self.min_field_accuracy:.3f}"
            )
        return found


# Model failures already end in the agent's fallback, so the only agent outcome that raises is
# a fallback that could not produce an output (EXTRACTION_FAILED): that fails its case. Anything
# else (an outage, a missing key, a broken setup) stops the run rather than grade as a regression.
async def run_agent_evals(
    agent: str,
    tasks: Sequence[EvalTask],
    run_case: Callable[[EvalTask], Awaitable[AgentResult]],
    *,
    min_field_accuracy: float,
) -> EvalReport:
    if not tasks:
        raise ConfigError(f"{agent} has no eval cases")
    cases: list[CaseResult] = []
    for task in tasks:
        try:
            result = await run_case(task)
        except ExtractionFailedError as error:
            reason = f"{error.code}: {error}"
            cases.append(
                CaseResult(task.id, False, FieldScore(0, len(_leaves(task.expected))), reason)
            )
            continue
        cases.append(grade_case(task.id, result, task.expected))
    return EvalReport(agent, tuple(cases), min_field_accuracy)
