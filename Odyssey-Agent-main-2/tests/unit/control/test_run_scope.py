from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from repo_layout import REPO_ROOT
from temporalio.client import Client
from urmp_contracts.errors import ConfigError
from urmp_contracts.execution import ExecOperation
from urmp_contracts.human import Decision
from urmp_contracts.manifests import (
    Manifest,
    ManifestOperation,
    PlanContext,
    arguments_digest,
)
from urmp_contracts.plan_seal import SealedPlan
from urmp_contracts.reconcile import ReconcileItem
from urmp_contracts.scope import SCOPE_DECISION, ScopeExclusion
from urmp_contracts.settings import load_settings
from urmp_control.engines.execution import exec_operations
from urmp_control.runs import Runs
from urmp_control.temporal.worker import discovery_run_input

pytestmark = pytest.mark.unit

EXAMPLE = REPO_ROOT / "config" / "profiles" / "example.yaml"
AT = datetime(2026, 12, 14, tzinfo=UTC)
OPERATOR = "user:contoso-operator"
REPO = ReconcileItem(entity="code.repo", key='["repo-a"]', label="code.repo:repo-a",
                     classification="absent", action="create")  # fmt: skip
ORPHAN = ReconcileItem(entity="code.repo", key='["old"]', label="code.repo:old",
                       classification="orphan", action="report")  # fmt: skip
ASKED = Decision(id=SCOPE_DECISION, run_id="run_1", question="Choose what moves.",
                 options=("all", "selected"), default="all")  # fmt: skip


TEAM_OP, REPO_OP = "op:run_1:1b2e000000000000", "op:run_1:4c4c000000000000"
TEAM_ARGS: dict[str, Any] = {"org": "contoso-target", "slug": "payments"}
REPO_ARGS: dict[str, Any] = {"org": "contoso-target", "name": "repo-a"}
PLAN = Manifest(
    tenant="contoso-poc", run_id="run_1", kind="plan",
    plan=PlanContext(source="azure-devops:contoso-source", target="github:contoso-target",
                     skill_pack="urmp-skills@0.26.0#sha256:" + "0" * 64,
                     gateway_version="0.1.0", gateway_policy="sha256:" + "1" * 64),
    operations=(
        ManifestOperation(operation_id=TEAM_OP, tool="github.teams.put",
                          args_sha256=arguments_digest(TEAM_ARGS), level=2,
                          entity="identity.team", kind="create", target="payments"),
        ManifestOperation(operation_id=REPO_OP, tool="github.repos.create",
                          args_sha256=arguments_digest(REPO_ARGS), level=1, entity="code.repo",
                          kind="create", target="repo-a"),
    ),
)  # fmt: skip


@dataclass
class FakeStore:
    saved: list[ScopeExclusion] = field(default_factory=list)

    async def find_manifest(
        self, tenant: str, run_id: str, manifest_hash: str
    ) -> tuple[Manifest, str | None] | None:
        return PLAN, None

    async def find_reconcile_items(self, tenant: str, run_id: str) -> list[ReconcileItem]:
        return [REPO, ORPHAN]

    async def find_scope_exclusions(self, tenant: str, run_id: str) -> list[ScopeExclusion]:
        return list(self.saved)

    async def save_scope_exclusions(
        self, tenant: str, run_id: str, exclusions: Sequence[ScopeExclusion]
    ) -> None:
        self.saved = list(exclusions)


@dataclass
class FakeExecution:
    async def operations(self, manifest_hash: str) -> tuple[ExecOperation, ...]:
        (team,) = [o for o in exec_operations(PLAN, {TEAM_OP: TEAM_ARGS, REPO_OP: REPO_ARGS}, {})
                   if o.operation_id == TEAM_OP]  # fmt: skip
        return (team.model_copy(update={"status": "succeeded", "output": {"ok": True},
                                        "created": True}),)  # fmt: skip


@dataclass
class _Result:
    plan: SealedPlan


@dataclass
class _Handle:
    async def result(self) -> _Result:
        return _Result(SealedPlan(tenant="contoso-poc", run_id="run_1",
                                  manifest_hash=PLAN.manifest_hash()))  # fmt: skip


def _runs(monkeypatch: pytest.MonkeyPatch, waiting: tuple[Decision, ...]) -> tuple[Runs, FakeStore]:
    async def pending(self: Runs, run_id: str) -> tuple[Decision, ...]:
        return waiting

    monkeypatch.setattr(Runs, "pending", pending)
    monkeypatch.setattr(Runs, "_run", lambda self, run_id: _Handle())
    store = FakeStore()
    runs = Runs(load_settings(EXAMPLE, {}), cast(Client, None), store, FakeExecution())
    return runs, store


async def test_the_scope_lists_what_the_plan_wants_without_orphans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs, _ = _runs(monkeypatch, (ASKED,))
    view = await runs.scope("run_1")
    assert view.open
    assert view.items == (REPO,)


async def test_a_chosen_scope_is_saved_with_who_and_why(monkeypatch: pytest.MonkeyPatch) -> None:
    runs, store = _runs(monkeypatch, (ASKED,))
    await runs.choose_scope("run_1", [("code.repo", '["repo-a"]')], OPERATOR, "not ready", AT)
    assert [(e.sealed(), e.by, e.reason) for e in store.saved] == [
        ('code.repo:["repo-a"]', OPERATOR, "not ready")
    ]


async def test_the_scope_cannot_change_once_the_run_moved_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs, store = _runs(monkeypatch, ())
    with pytest.raises(ConfigError, match="not waiting for its scope"):
        await runs.choose_scope("run_1", [("code.repo", '["repo-a"]')], OPERATOR, "late", AT)
    assert store.saved == []


async def test_an_object_the_plan_does_not_hold_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    runs, store = _runs(monkeypatch, (ASKED,))
    with pytest.raises(ConfigError, match="not in the plan"):
        await runs.choose_scope("run_1", [("code.repo", '["old"]')], OPERATOR, "why", AT)
    assert store.saved == []


def test_the_run_input_carries_the_scope_setting() -> None:
    settings = load_settings(EXAMPLE, {})
    on = settings.model_copy(update={"plan": settings.plan.model_copy(
        update={"scope_selection": True})})  # fmt: skip
    assert discovery_run_input(on, "run_1", started_by=OPERATOR).scope_selection
    assert not discovery_run_input(settings, "run_1", started_by=OPERATOR).scope_selection


async def test_only_an_operator_chooses_the_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    runs, store = _runs(monkeypatch, (ASKED,))
    with pytest.raises(ConfigError, match="not an operator"):
        await runs.choose_scope("run_1", [("code.repo", '["repo-a"]')], "user:contoso-approver",
                                "why", AT)  # fmt: skip
    assert store.saved == []


async def test_the_plans_writes_carry_their_status_in_level_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs, _ = _runs(monkeypatch, ())
    views = await runs.operations("run_1")
    assert [(v.level, v.target, v.status, v.created) for v in views] == [
        (1, "repo-a", "pending", False),
        (2, "payments", "succeeded", True),
    ]
