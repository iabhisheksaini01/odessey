import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from extraction_rig import PACK
from fastapi.testclient import TestClient
from repo_layout import REPO_ROOT
from temporalio.service import RPCError, RPCStatusCode
from urmp_contracts.catalog import load_catalog
from urmp_contracts.errors import ConfigError
from urmp_contracts.human import AnswerDecision, ApprovePlan, Decision, HumanAnswer
from urmp_contracts.ids import RUN_ID
from urmp_contracts.settings import Settings, load_settings
from urmp_control.api import build_app, new_run_id, profile_view
from urmp_control.cli import target_skills
from urmp_control.runs import DecisionView, ExecutionState, Runs, ScopeView

pytestmark = pytest.mark.unit

EXAMPLE = REPO_ROOT / "config" / "profiles" / "example.yaml"
OPERATOR = "user:operator-1"
AT = datetime(2026, 12, 14, tzinfo=UTC)
DECISION = Decision(id="dec:topology", run_id="run_1", question="Which topology?",
                    options=("a", "b"), default="a")  # fmt: skip


@dataclass
class _Handle:
    id: str


@dataclass
class FakeRuns:
    started: list[tuple[str, str]] = field(default_factory=list)
    answers: list[AnswerDecision] = field(default_factory=list)
    approvals: list[ApprovePlan] = field(default_factory=list)
    executed: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = field(default_factory=list)
    scoped: list[tuple[list[tuple[str, str]], str, str]] = field(default_factory=list)
    missing: bool = False
    catalog: None = None
    skills: dict[str, Any] = field(default_factory=dict)

    async def start(self, run_id: str, started_by: str) -> _Handle:
        self.started.append((run_id, started_by))
        return _Handle(f"tenant-a.{run_id}.discover")

    async def pending(self, run_id: str) -> tuple[Decision, ...]:
        if self.missing:
            raise RPCError("workflow not found", RPCStatusCode.NOT_FOUND, b"")
        return (DECISION,)

    async def decide(self, run_id: str, answer: AnswerDecision, rollback: bool) -> HumanAnswer:
        self.answers.append(answer)
        return HumanAnswer(kind="decision", key=answer.decision_id, choice=answer.choice,
                           by=answer.by, at=AT)  # fmt: skip

    async def approve_plan(self, run_id: str, update: ApprovePlan) -> HumanAnswer:
        self.approvals.append(update)
        return HumanAnswer(kind="plan", key=update.manifest_hash, choice=update.choice,
                           by=update.approver, at=AT)  # fmt: skip

    async def execute(
        self, run_id: str, by: str, entities: tuple[str, ...], targets: tuple[str, ...]
    ) -> tuple[str, str]:
        if run_id == "run_unapproved":
            raise ConfigError(f"run {run_id} has no approved plan to execute")
        self.executed.append((by, entities, targets))
        return f"tenant-a.{run_id}.execute", "sha256:" + "a" * 64

    async def scope(self, run_id: str) -> ScopeView:
        return ScopeView(True, (), ())

    async def choose_scope(
        self, run_id: str, left_out: list[tuple[str, str]], by: str, reason: str, at: datetime
    ) -> ScopeView:
        self.scoped.append((left_out, by, reason))
        return ScopeView(True, (), ())

    async def explained(
        self, decisions: Sequence[Decision], run_id: str
    ) -> tuple[DecisionView, ...]:
        return tuple(DecisionView(d, "A title", {o: f"does {o}" for o in d.options})
                     for d in decisions)  # fmt: skip

    async def execution(self, run_id: str, rollback: bool) -> ExecutionState:
        return ExecutionState("not_started", (), ())


@pytest.fixture
def settings() -> Settings:
    return load_settings(EXAMPLE, {})


def _client(settings: Settings, runs: FakeRuns) -> TestClient:
    return TestClient(build_app(settings, cast(Runs, runs)))


def _text(value: Any) -> str:
    return repr(value)


def test_the_profile_view_holds_no_secret_refs(settings: Settings) -> None:
    assert "secret://" not in _text(profile_view(settings))


def test_the_profile_is_served_as_json(settings: Settings) -> None:
    answer = _client(settings, FakeRuns()).get("/api/profile")
    assert answer.status_code == 200
    assert answer.json()["source"]["org_url"].startswith("https://")


def test_a_new_run_id_is_a_valid_run_id() -> None:
    made = new_run_id(datetime(2026, 12, 14, 9, 5, 7, tzinfo=UTC))
    assert made == "run_1214090507"
    assert re.fullmatch(RUN_ID, made)


def test_starting_a_run_names_who_started_it(settings: Settings) -> None:
    runs = FakeRuns()
    answer = _client(settings, runs).post("/api/runs", json={"by": OPERATOR, "run_id": "run_7"})
    assert answer.status_code == 202
    assert answer.json()["run_id"] == "run_7"
    assert runs.started == [("run_7", OPERATOR)]


def test_a_body_with_an_unknown_field_is_refused(settings: Settings) -> None:
    runs = FakeRuns()
    answer = _client(settings, runs).post("/api/runs", json={"by": OPERATOR, "admin": True})
    assert answer.status_code == 400
    assert runs.started == []


def test_a_decision_is_answered_by_the_id_in_the_path(settings: Settings) -> None:
    runs = FakeRuns()
    body = {"choice": "b", "by": OPERATOR, "reason": "fits the org"}
    answer = _client(settings, runs).post("/api/runs/run_1/decisions/dec:topology", json=body)
    assert answer.status_code == 200
    assert [(a.decision_id, a.choice, a.reason) for a in runs.answers] == [
        ("dec:topology", "b", "fits the org")
    ]


def test_pending_decisions_are_listed_with_what_each_option_does(settings: Settings) -> None:
    (found,) = _client(settings, FakeRuns()).get("/api/runs/run_1/decisions").json()
    assert found["options"] == ["a", "b"]
    assert found["option_texts"] == {"a": "does a", "b": "does b"}
    assert found["title"] == "A title"


def test_the_catalog_names_levels_entities_and_roles(settings: Settings) -> None:
    runs = FakeRuns()
    runs.catalog = load_catalog(PACK.root)  # type: ignore[assignment]
    runs.skills = target_skills(PACK, settings)
    found = _client(settings, runs).get("/api/catalog").json()
    assert found["levels"]["3"]["name"] == "Repositories"
    assert found["entities"]["integrations.webhook"]["level"] == 9
    assert found["roles"]["plan"] == "approver"


def test_a_run_temporal_does_not_know_is_404(settings: Settings) -> None:
    answer = _client(settings, FakeRuns(missing=True)).get("/api/runs/run_1/decisions")
    assert answer.status_code == 404


def test_the_plan_approval_names_the_approver(settings: Settings) -> None:
    runs = FakeRuns()
    body = {"manifest_hash": "sha256:" + "b" * 64, "by": "user:approver-1",
            "acknowledged": ["rule:widening"]}  # fmt: skip
    answer = _client(settings, runs).post("/api/runs/run_1/plan/approve", json=body)
    assert answer.status_code == 200
    assert [(a.approver, a.acknowledged) for a in runs.approvals] == [
        ("user:approver-1", ("rule:widening",))
    ]


def test_execute_passes_the_chosen_entities_and_targets(settings: Settings) -> None:
    runs = FakeRuns()
    body = {"by": OPERATOR, "entities": ["code.repo"], "targets": ["repo-a"]}
    answer = _client(settings, runs).post("/api/runs/run_1/execute", json=body)
    assert answer.status_code == 202
    assert runs.executed == [(OPERATOR, ("code.repo",), ("repo-a",))]


def test_execute_without_an_approved_plan_is_refused(settings: Settings) -> None:
    answer = _client(settings, FakeRuns()).post("/api/runs/run_unapproved/execute",
                                                json={"by": OPERATOR})  # fmt: skip
    assert answer.status_code == 400
    assert "no approved plan" in answer.json()["error"]


def test_a_rollback_needs_a_reason(settings: Settings) -> None:
    answer = _client(settings, FakeRuns()).post("/api/runs/run_1/rollback",
                                                json={"by": OPERATOR, "reason": ""})  # fmt: skip
    assert answer.status_code == 400


def test_a_scope_choice_names_the_objects_who_and_why(settings: Settings) -> None:
    runs = FakeRuns()
    body = {"by": OPERATOR, "reason": "phase two",
            "left_out": [{"entity": "code.repo", "key": '["repo-a"]'}]}  # fmt: skip
    answer = _client(settings, runs).put("/api/runs/run_1/scope", json=body)
    assert answer.status_code == 200
    assert runs.scoped == [([("code.repo", '["repo-a"]')], OPERATOR, "phase two")]


def test_a_scope_choice_needs_a_reason(settings: Settings) -> None:
    runs = FakeRuns()
    answer = _client(settings, runs).put("/api/runs/run_1/scope",
                                         json={"by": OPERATOR, "reason": ""})  # fmt: skip
    assert answer.status_code == 400
    assert runs.scoped == []


def test_the_api_publishes_an_openapi_description(settings: Settings) -> None:
    found = _client(settings, FakeRuns()).get("/openapi.json").json()
    assert set(found["paths"]["/api/runs/{run_id}/scope"]) == {"get", "put"}
    assert "ChooseScope" in found["components"]["schemas"]


def test_swagger_docs_are_served(settings: Settings) -> None:
    answer = _client(settings, FakeRuns()).get("/docs")
    assert answer.status_code == 200
    assert "swagger" in answer.text.lower()
