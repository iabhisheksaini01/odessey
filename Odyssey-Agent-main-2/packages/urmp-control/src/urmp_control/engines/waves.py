from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from pydantic import JsonValue
from urmp_contracts.errors import ConfigError
from urmp_contracts.lanes import Lane, LaneRules
from urmp_contracts.org_dag import PlannedOp
from urmp_contracts.settings import WEEKDAYS, PlanSettings
from urmp_contracts.tools.ado import PipelineRunHours
from urmp_contracts.waves import WaveWindow

from urmp_control.engines.mapping.engine import row_matches

# Lanes, waves and quiet windows (doc 10, 10.2; ADR-058). Pure: the activity gathers each
# repository's facts, its dependencies and the pipeline runs.
REPO, RULESET = "code.repo", "code.ruleset"
WEEK_HOURS = 7 * 24


# One repository of the plan: key is "project/name" in the source, target its name on GitHub.
@dataclass(frozen=True, slots=True)
class RepoFacts:
    key: str
    project: str
    target: str
    native: int = 0
    emulated: int = 0
    gap: int = 0
    pending: int = 0
    decisions: int = 0
    disabled_source: bool = False
    depends_on: tuple[str, ...] = field(default=())

    def facts(self) -> dict[str, JsonValue]:
        return {
            "native": self.native, "emulated": self.emulated, "gap": self.gap,
            "pending": self.pending, "decisions": self.decisions,
            "disabled_source": self.disabled_source,
        }  # fmt: skip


def lane_of(repo: RepoFacts, rules: LaneRules) -> tuple[Lane, str]:
    facts = repo.facts()
    rule = next(r for r in rules.rules if row_matches(r.when, facts))
    return rule.lane, rule.why


# Each repository one wave after the latest of those it depends on, within cap repositories per
# wave; a full wave spills forward. A dependency on a repository outside the plan is reported.
def assign_waves(
    repos: Sequence[RepoFacts], cap: int
) -> tuple[dict[str, int], list[tuple[str, str]]]:
    known = {r.key: r for r in repos}
    outside = sorted((r.key, d) for r in repos for d in r.depends_on if d not in known)
    waiting = {r.key: {d for d in r.depends_on if d in known} for r in repos}
    waves: dict[str, int] = {}
    count: Counter[int] = Counter()
    while waiting:
        ready = sorted(k for k, deps in waiting.items() if deps <= set(waves))
        if not ready:
            raise ConfigError(f"plan: dependency cycle among {', '.join(sorted(waiting))}")
        for key in ready:
            wave = max((waves[d] for d in known[key].depends_on if d in waves), default=0) + 1
            while count[wave] >= cap:
                wave += 1
            waves[key] = wave
            count[wave] += 1
            del waiting[key]
    return waves, outside


def _base(op: PlannedOp, repo_waves: Mapping[str, int]) -> int:
    if op.entity == REPO:
        return repo_waves.get(op.target, 0)
    repository = op.item.get("repository")
    if op.entity == RULESET and isinstance(repository, str):
        return repo_waves.get(repository, 0)
    return 0


# An operation runs in its repository's wave, or wave 0 when it has none, and never before an
# operation it waits for. The operations come in plan order, so one pass settles them.
def op_waves(ops: Sequence[PlannedOp], repo_waves: Mapping[str, int]) -> dict[str, int]:
    found: dict[str, int] = {}
    for op in sorted(ops, key=lambda o: o.order):
        before = [found[e.before] for e in op.after if e.before in found]
        found[op.operation_id] = max([_base(op, repo_waves), *before])
    return found


# The weekly span of window hours with the fewest runs, in UTC; fewer runs than min_runs show no
# reliable quiet time, so the profile's default window applies.
def quiet_window(found: Sequence[PipelineRunHours], settings: PlanSettings) -> WaveWindow:
    cells: Counter[int] = Counter()
    for project in found:
        for hour in project.hours:
            cells[hour.weekday * 24 + hour.hour] += hour.runs
    total = sum(cells.values())
    if total < settings.min_runs:
        default = settings.default_window
        return WaveWindow(**default.model_dump(), source="default", runs=total)
    span = settings.window_hours
    start = min(
        range(WEEK_HOURS), key=lambda s: (sum(cells[(s + i) % WEEK_HOURS] for i in range(span)), s)
    )
    return WaveWindow(weekday=WEEKDAYS[start // 24], start=f"{start % 24:02d}:00", hours=span,
                      timezone="UTC", source="runs", runs=total)  # fmt: skip
