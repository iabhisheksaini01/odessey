from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import JsonValue, ValidationError
from urmp_contracts.base import ContractModel
from urmp_contracts.digest import sha256_hex
from urmp_contracts.errors import describe_validation_error
from urmp_contracts.ids import make_operation_id
from urmp_contracts.rule_scenarios import (
    BLOCKING,
    CaseResult,
    RuleScenario,
    SandboxStep,
    ScenarioStep,
    StepOutcome,
)
from urmp_contracts.rules import CaseOutcome, RuleStatus, RuleVersion
from urmp_contracts.tools.github import RulesetState
from urmp_contracts.tools.sandbox import (
    SandboxBranch,
    SandboxCheck,
    SandboxFile,
    SandboxForcePush,
    SandboxMerge,
    SandboxPull,
    SandboxRepo,
)

from urmp_control.engines.mapping.dsl import MappingError
from urmp_control.engines.mapping.engine import render

# Sandbox validation (doc 10, 11.3; ADR-065), the part that decides. Pure: rendering a scenario
# into the operations the sandbox manifest approves, and judging what GitHub did. Every argument
# is known before the first write, so the manifest can pin each one.

# The sandbox gateway tool behind each step. apply_rule uses the migration's own ruleset write.
STEP_TOOLS: Mapping[str, str] = {
    "create_repo": "github.sandbox.create_repo",
    "delete_repo": "github.sandbox.delete_repo",
    "apply_rule": "github.rulesets.put",
    "put_file": "github.sandbox.put_file",
    "create_branch": "github.sandbox.create_branch",
    "force_push": "github.sandbox.force_push",
    "open_pr": "github.sandbox.open_pr",
    "merge_pr": "github.sandbox.merge_pr",
    "read_check": "github.sandbox.read_check",
}
# Each tool's argument contract: a step's arguments are checked when rendered, and the manifest
# pins them in the form the gateway checks them in.
STEP_MODELS: Mapping[str, type[ContractModel]] = {
    "github.sandbox.create_repo": SandboxRepo,
    "github.sandbox.delete_repo": SandboxRepo,
    "github.rulesets.put": RulesetState,
    "github.sandbox.put_file": SandboxFile,
    "github.sandbox.create_branch": SandboxBranch,
    "github.sandbox.force_push": SandboxForcePush,
    "github.sandbox.open_pr": SandboxPull,
    "github.sandbox.merge_pr": SandboxMerge,
    "github.sandbox.read_check": SandboxCheck,
}
DEFAULT_BRANCH = "main"
Phase = Literal["setup", "case", "teardown"]


class ScenarioError(Exception):
    pass


# Where a validation run works: a fresh repository per run in the sandbox org.
@dataclass(frozen=True, slots=True)
class SandboxPlace:
    org: str
    repo: str
    branch: str = DEFAULT_BRANCH

    def values(self) -> dict[str, JsonValue]:
        return {"org": self.org, "repo": self.repo, "branch": self.branch}


def sandbox_repo(rule: RuleVersion, run_id: str) -> str:
    key = sha256_hex(f"{rule.rule_id}@{rule.version}\n{run_id}".encode())[:10]
    return f"urmp-sbx-{key}"


# The GitHub feature a rule lowers to: what picks its scenario.
def rule_feature(rule: RuleVersion) -> str | None:
    lowering = rule.emit.get("github_lowering")
    feature = lowering.get("ruleset_rule") if isinstance(lowering, dict) else None
    return feature if isinstance(feature, str) else None


def pack_scenario(rule: RuleVersion, scenarios: Mapping[str, RuleScenario]) -> RuleScenario | None:
    feature = rule_feature(rule)
    scenario = scenarios.get(feature) if feature else None
    if scenario is None:
        return None
    selector = scenario.applies_to
    form = rule.emit.get("proposed_ir")
    entity = form.get("entity") if isinstance(form, dict) else None
    if selector.entity is not None and selector.entity != entity:
        return None
    if selector.lowering is not None and selector.lowering is not rule.lowering:
        return None
    return scenario


# A rule's form lowered for the sandbox repository: the arguments of the ruleset write, as the
# migration's lowering builds them (the activity passes it in).
Lower = Callable[[SandboxPlace], dict[str, JsonValue]]


def _render(value: JsonValue, context: dict[str, JsonValue], where: str) -> JsonValue:
    try:
        return render(value, context, {})
    except MappingError as error:
        raise ScenarioError(f"{where}: {error}") from None


def _step(
    step: ScenarioStep,
    index: int,
    phase: Phase,
    case: str | None,
    context: dict[str, JsonValue],
    place: SandboxPlace,
    run_id: str,
    lower: Lower,
) -> SandboxStep:
    where = f"{phase}{f' {case}' if case else ''} step {index + 1} ({step.action})"
    if step.action == "apply_rule":
        args: dict[str, JsonValue] = lower(place)
    else:
        rendered = _render(dict(step.args), context, where)
        if not isinstance(rendered, dict):
            raise ScenarioError(f"{where}: arguments must render to a mapping")
        # render leaves out a key whose value is null; a step argument must not go missing.
        if missing := sorted(set(step.args) - set(rendered)):
            raise ScenarioError(f"{where}: {', '.join(missing)} rendered to nothing")
        args = {"org": place.org, "repo": place.repo, **rendered}
    tool = STEP_TOOLS[step.action]
    try:
        args = STEP_MODELS[tool].model_validate(args).model_dump(mode="json")
    except ValidationError as error:
        raise ScenarioError(f"{where}: {describe_validation_error(error)}") from None
    target = f"sandbox:{place.repo}:{phase}:{case or '-'}:{index}"
    return SandboxStep(
        operation_id=make_operation_id(run_id=run_id, target_entity=target, action=step.action),
        phase=phase, case=case, tool=tool, args=args, expect=step.expect,
        actor=step.actor,
    )  # fmt: skip


# The rule is lowered once, for the sandbox repository; params are rendered from what GitHub
# will enforce ($.feature) and the rule's form ($.rule); then every step, in order.
def sandbox_steps(
    scenario: RuleScenario,
    form: Mapping[str, JsonValue],
    place: SandboxPlace,
    run_id: str,
    lower: Lower,
) -> tuple[SandboxStep, ...]:
    lowered = lower(place)
    feature = scenario.applies_to.github_feature
    rules = lowered.get("rules")
    found = next((r for r in rules if isinstance(r, dict) and r.get("type") == feature), None) if (
        isinstance(rules, list)
    ) else None  # fmt: skip
    if found is None:
        raise ScenarioError(f"the rule lowers to no {feature} rule on GitHub")
    # Teams named as bypass actors do not exist in the sandbox org, and showing a bypass needs
    # an actor besides the App: the rule waits rather than fail a setup that proves nothing.
    bypass = lowered.get("bypass_teams")
    if isinstance(bypass, list) and bypass:
        raise ScenarioError(
            f"its ruleset lets {len(bypass)} teams bypass it; the sandbox has no such teams and "
            "showing a bypass needs a second sandbox account"
        )
    # What GitHub will enforce: the scenario reads the lowered rule's own parameters.
    parameters = found.get("parameters")
    context: dict[str, JsonValue] = {
        "rule": dict(form),
        "feature": parameters if isinstance(parameters, dict) else {},
        "sandbox": place.values(),
    }
    params = {
        name: _render(value, context, f"param {name}") for name, value in scenario.params.items()
    }
    context["params"] = params
    cases = [
        c for c in scenario.cases
        if c.when is None or _render(c.when, context, f"case {c.name} when") not in _OFF
    ]  # fmt: skip
    if not any((s.expect or {}).get("outcome") in BLOCKING for c in cases for s in c.steps):
        raise ScenarioError(
            f"{scenario.id} has no case for what this rule enforces on GitHub, so nothing it "
            "could show would block or refuse anything; it needs a scenario of its own"
        )

    def applied(_: SandboxPlace) -> dict[str, JsonValue]:
        return lowered

    steps = [
        _step(s, i, "setup", None, context, place, run_id, applied)
        for i, s in enumerate(scenario.setup)
    ]
    for case in cases:
        steps += [
            _step(s, i, "case", case.name, context, place, run_id, applied)
            for i, s in enumerate(case.steps)
        ]
    steps += [
        _step(s, i, "teardown", None, context, place, run_id, applied)
        for i, s in enumerate(scenario.teardown)
    ]
    return tuple(steps)


# What a case's when must not be for it to run: absent, off, zero or empty.
_OFF: tuple[JsonValue, ...] = (None, False, 0, "", [], {})


def _mismatch(step: SandboxStep, observed: Mapping[str, JsonValue]) -> str | None:
    for key, wanted in sorted((step.expect or {}).items()):
        if observed.get(key) != wanted:
            seen = observed.get(key, "nothing")
            return f"{step.tool} expected {key}={wanted}, saw {seen}"
    return None


# A case passes when each of its steps ran and every expectation held, and fails only when
# GitHub was seen doing something else. A failed setup step, a tool error or a step that never
# ran leaves the case not_run: it tested nothing, so it neither passes nor rejects the rule.
def judge(steps: Sequence[SandboxStep], outcomes: Sequence[StepOutcome]) -> tuple[CaseResult, ...]:
    by_id = {o.operation_id: o for o in outcomes}
    setup_error = next(
        (f"setup {s.tool}: {by_id[s.operation_id].error}" for s in steps
         if s.phase == "setup" and s.operation_id in by_id and by_id[s.operation_id].error),
        None,
    )  # fmt: skip
    cases = list(dict.fromkeys(s.case for s in steps if s.phase == "case" and s.case))
    results = []
    for case in cases:
        result: CaseOutcome = "passed"
        why = setup_error
        if why is not None:
            result = "not_run"
        for step in (s for s in steps if s.case == case):
            if why is not None:
                break
            outcome = by_id.get(step.operation_id)
            if outcome is None or outcome.error is not None:
                result = "not_run"
                why = (
                    f"{step.tool} did not run"
                    if outcome is None
                    else f"{step.tool}: {outcome.error}"
                )
            elif (why := _mismatch(step, outcome.observed)) is not None:
                result = "failed"
        results.append(CaseResult(case=case, result=result, why=why[:500] if why else None))
    return tuple(results)


# Only a case that saw GitHub do something else rejects the rule; one that did not run leaves it
# waiting for another validation (ADR-066).
def validated_status(results: Sequence[CaseResult]) -> tuple[RuleStatus, str | None]:
    if any(r.result == "failed" for r in results):
        return "rejected", None
    if results and all(r.result == "passed" for r in results):
        return "pending_approval", None
    not_run = sum(r.result == "not_run" for r in results)
    return "pending_validation", (
        f"{not_run} of {len(results)} cases did not run, so nothing was proved either way; "
        "validate it again once the cause is fixed"
    )
