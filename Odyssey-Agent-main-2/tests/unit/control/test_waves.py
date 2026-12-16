from datetime import date
from typing import Any

import pytest
from repo_layout import SKILLS_DIR
from urmp_contracts.errors import ConfigError
from urmp_contracts.lanes import load_lane_rules
from urmp_contracts.org_dag import DagEdge, PlannedOp
from urmp_contracts.settings import PlanSettings
from urmp_contracts.tools.ado import PipelineRunHours, RunHour
from urmp_control.engines.waves import (
    RepoFacts,
    assign_waves,
    lane_of,
    op_waves,
    quiet_window,
)

pytestmark = pytest.mark.unit

# Doc 10, 10.2 (ADR-058): lanes from the pack's rules, waves after dependencies within a cap,
# operations in their repository's wave, and the quietest window or the default.
RULES = load_lane_rules(SKILLS_DIR)


def repo(name: str, project: str = "Platform", **facts: Any) -> RepoFacts:
    return RepoFacts(key=f"{project}/{name}", project=project, target=name, **facts)


@pytest.mark.parametrize(
    ("facts", "lane", "why"),
    [
        ({}, "express", "every rule is native and nothing waits for a human"),
        ({"emulated": 1}, "assisted", "a rule is emulated on GitHub"),
        (
            {"pending": 1, "emulated": 1},
            "assisted",
            "a rule waits for the sandbox, a handle or a setting",
        ),
        ({"decisions": 1}, "assisted", "a human decided something about it"),
        ({"gap": 1, "decisions": 1}, "expert", "GitHub cannot carry one of its rules"),
        ({"disabled_source": True}, "expert", "the source repository is disabled"),
    ],
)
def test_the_first_matching_lane_rule_decides(facts: dict[str, Any], lane: str, why: str) -> None:
    assert lane_of(repo("r", **facts), RULES) == (lane, why)


def test_a_repository_waits_one_wave_after_what_it_depends_on() -> None:
    web = repo("checkout-web", "Checkout", depends_on=("Platform/common-lib",))
    repos = [repo("common-lib"), web, repo("payments-api", "Payments")]
    waves, outside = assign_waves(repos, cap=20)
    assert waves == {
        "Platform/common-lib": 1,
        "Checkout/checkout-web": 2,
        "Payments/payments-api": 1,
    }
    assert outside == []


def test_a_full_wave_spills_into_the_next() -> None:
    waves, _ = assign_waves([repo("a"), repo("b"), repo("c")], cap=2)
    assert sorted(waves.values()) == [1, 1, 2]


def test_a_dependency_outside_the_plan_is_reported_not_waited_for() -> None:
    waves, outside = assign_waves([repo("web", depends_on=("Other/lib",))], cap=20)
    assert waves == {"Platform/web": 1}
    assert outside == [("Platform/web", "Other/lib")]


def test_a_dependency_cycle_fails_the_plan() -> None:
    with pytest.raises(ConfigError, match="dependency cycle"):
        assign_waves([repo("a", depends_on=("Platform/b",)), repo("b", depends_on=("Platform/a",))],
                     cap=20)  # fmt: skip


def op(n: int, entity: str, target: str, level: int, *after: int, **item: Any) -> PlannedOp:
    edges = tuple(DagEdge(before=f"op:run_0007:{b:016x}", type="reference", why="w") for b in after)
    return PlannedOp(operation_id=f"op:run_0007:{n:016x}", kind="create", entity=entity,
                     target=target, level=level, order=n, item=item, after=edges)  # fmt: skip


def test_operations_take_their_repositorys_wave_or_the_latest_they_wait_for() -> None:
    ops = [
        op(0, "identity.team", "payments", 2),
        op(1, "code.repo", "common-lib", 3),
        op(2, "code.repo", "checkout-web", 3),
        op(3, "identity.team", "payments", 4, 0, 1, 2),
        op(4, "code.ruleset", "checkout-web/[urmp] main", 5, 2, repository="checkout-web"),
    ]
    found = op_waves(ops, {"common-lib": 1, "checkout-web": 2})
    assert [found[o.operation_id] for o in ops] == [0, 1, 2, 2, 2]


SETTINGS = PlanSettings(min_runs=3, window_hours=2)


def hours(*cells: tuple[int, int, int]) -> PipelineRunHours:
    found = tuple(RunHour(weekday=w, hour=h, runs=n) for w, h, n in cells)
    return PipelineRunHours(project="Payments", since=date(2026, 11, 9),
                            runs=sum(c[2] for c in cells), hours=found)  # fmt: skip


def test_too_few_runs_fall_back_to_the_default_window() -> None:
    window = quiet_window([hours((3, 7, 1))], SETTINGS)
    assert (window.source, window.weekday, window.start, window.runs) == (
        "default", "saturday", "02:00", 1,
    )  # fmt: skip


def test_the_quietest_span_of_the_week_is_chosen_in_utc() -> None:
    busy = [(d, h, 5) for d in range(7) for h in range(24) if (d, h) not in ((2, 3), (2, 4))]
    window = quiet_window([hours(*busy)], SETTINGS)
    assert (window.source, window.weekday, window.start, window.hours, window.timezone) == (
        "runs", "wednesday", "03:00", 2, "UTC",
    )  # fmt: skip


def test_runs_of_several_projects_add_up() -> None:
    window = quiet_window([hours((0, 1, 2)), hours((0, 2, 2))], SETTINGS)
    assert (window.source, window.runs) == ("runs", 4)


def test_a_ruleset_takes_its_repositorys_wave_even_with_nothing_to_wait_for() -> None:
    ruleset = op(0, "code.ruleset", "worker/[urmp] main", 5, repository="payments-worker")
    assert op_waves([ruleset], {"payments-worker": 1})[ruleset.operation_id] == 1


def test_equally_quiet_spans_pick_the_earliest_in_the_week() -> None:
    quiet = {(0, 1), (0, 2), (3, 5), (3, 6)}
    busy = [(d, h, 5) for d in range(7) for h in range(24) if (d, h) not in quiet]
    window = quiet_window([hours(*busy)], SETTINGS)
    assert (window.weekday, window.start) == ("monday", "01:00")
