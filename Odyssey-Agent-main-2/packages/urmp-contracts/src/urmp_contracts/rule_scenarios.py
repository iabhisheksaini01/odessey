from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal, Self

import yaml
from pydantic import Field, JsonValue, ValidationError, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.canonical.entity import Lowering
from urmp_contracts.errors import ConfigError, describe_validation_error
from urmp_contracts.ids import NonEmpty, Sha256Digest
from urmp_contracts.rules import CaseOutcome, RuleRef

# Behavioural validation of a learned rule in the sandbox org (doc 10, 11.3; ADR-065): not "the
# ruleset was created" but "it blocks what the source blocked, and lets through what it let
# through". A scenario is data: setup, cases and teardown made of steps, each a sandbox gateway
# tool with arguments rendered from the rule's form and an expectation on what GitHub did. A new
# kind of rule needs a new scenario, not new code; a new kind of step needs one sandbox tool.

ScenarioId = Annotated[
    str, Field(pattern=r"^scenario:[a-z0-9]+(?:[._-][a-z0-9]+)*$", max_length=128)
]
# The sandbox tools a step may name (urmp_gateway.toolboxes.github.sandbox). apply_rule lowers
# the rule's form through the pack's GitHub maps, as the migration would, and applies the result.
StepAction = Literal[
    "create_repo",
    "delete_repo",
    "apply_rule",
    "put_file",
    "create_branch",
    "force_push",
    "open_pr",
    "merge_pr",
    "read_check",
]
# Who acts: the App, or a named sandbox account the scenario needs (an actor the App cannot be,
# such as a member without a bypass). A scenario needing an actor the profile lacks cannot run.
ActorName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]*$", max_length=40)]
APP_ACTOR = "app"


class ScenarioStep(ContractModel):
    action: StepAction
    # Rendered with the mapping DSL against {rule, params, sandbox}: $.paths and functions.
    args: dict[NonEmpty, JsonValue] = Field(default_factory=dict)
    # What GitHub must have done, as a subset of the step's observation, such as
    # {outcome: refused}. None for a step that only sets up.
    expect: dict[NonEmpty, JsonValue] | None = None
    actor: ActorName = APP_ACTOR

    # YAML writes a step as {action: args} with optional expect and actor beside it.
    @model_validator(mode="before")
    @classmethod
    def _short_form(cls, raw: Any) -> Any:
        if not isinstance(raw, dict) or "action" in raw:
            return raw
        extra = {k: raw[k] for k in ("expect", "actor") if k in raw}
        named = [k for k in raw if k not in extra]
        if len(named) != 1:
            raise ValueError("a step names exactly one action")
        (action,) = named
        args = raw[action]
        return {"action": action, "args": {} if args is None else args, **extra}


# The outcomes that show a rule at work: at least one case expects one.
BLOCKING = frozenset({"refused", "blocked"})


class ScenarioCase(ContractModel):
    name: Annotated[str, Field(pattern=r"^[a-z0-9_]+$", max_length=80)]
    # What the case proves, in plain words, for the human who approves the scenario.
    proves: NonEmpty
    # An expression over what GitHub will enforce ($.feature) and the rule's form ($.rule): the
    # case runs only for a rule that enforces what it shows (true, a number above 0, a value).
    when: NonEmpty | None = None
    steps: Annotated[tuple[ScenarioStep, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _expects_something(self) -> Self:
        if not any(step.expect for step in self.steps):
            raise ValueError(f"case {self.name} expects nothing, so it proves nothing")
        return self


# Which rules a scenario validates: by their GitHub lowering (ruleset rule type or other GitHub
# feature) and, optionally, the canonical entity and lowering kind.
class ScenarioSelector(ContractModel):
    github_feature: NonEmpty
    entity: NonEmpty | None = None
    lowering: Lowering | None = None


class RuleScenario(ContractModel):
    schema_version: ClassVar[str] = "1.1.0"
    id: ScenarioId
    version: Annotated[int, Field(ge=1)]
    title: NonEmpty
    applies_to: ScenarioSelector
    needs: tuple[ActorName, ...] = ()
    # Named values rendered from the rule before the steps, such as an example blocked path.
    params: dict[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")], JsonValue] = Field(
        default_factory=dict
    )
    setup: tuple[ScenarioStep, ...] = ()
    cases: Annotated[tuple[ScenarioCase, ...], Field(min_length=1)]
    teardown: tuple[ScenarioStep, ...] = ()

    @model_validator(mode="after")
    def _well_formed(self) -> Self:
        names = [case.name for case in self.cases]
        if len(set(names)) != len(names):
            raise ValueError("case names must be unique")
        if any(step.expect for step in (*self.setup, *self.teardown)):
            raise ValueError("setup and teardown steps expect nothing; cases do")
        setup = [step.action for step in self.setup]
        if not setup or setup[0] != "create_repo" or "apply_rule" not in setup:
            raise ValueError("setup creates the repository first and applies the rule")
        if [step.action for step in self.teardown][-1:] != ["delete_repo"]:
            raise ValueError("teardown ends by deleting the repository")
        outcomes = {(s.expect or {}).get("outcome") for c in self.cases for s in c.steps}
        if not outcomes & BLOCKING:
            raise ValueError("a case must prove the rule refuses or blocks something")
        acting = {s.actor for s in self.steps()} - {APP_ACTOR}
        if missing := sorted(acting - set(self.needs)):
            raise ValueError(f"steps act as {', '.join(missing)}, which needs does not list")
        return self

    def steps(self) -> tuple[ScenarioStep, ...]:
        return (*self.setup, *(s for c in self.cases for s in c.steps), *self.teardown)


ScenarioOrigin = Literal["pack", "agent"]


# The scenario a rule version is validated with, and who wrote it. Either way a human approves
# it before it runs (ADR-065): no AI-written test judges AI-written rules unchecked.
class ChosenScenario(ContractModel):
    rule: RuleRef
    scenario: RuleScenario
    origin: ScenarioOrigin
    scenario_sha256: Sha256Digest


# One step as the sandbox manifest holds it: rendered, with its operation id.
class SandboxStep(ContractModel):
    operation_id: NonEmpty
    phase: Literal["setup", "case", "teardown"]
    case: NonEmpty | None = None
    tool: NonEmpty
    args: dict[NonEmpty, JsonValue]
    expect: dict[NonEmpty, JsonValue] | None = None
    actor: ActorName = APP_ACTOR


# What one step saw: the tool's observation, or the error that stopped it.
class StepOutcome(ContractModel):
    operation_id: NonEmpty
    observed: dict[NonEmpty, JsonValue] = Field(default_factory=dict)
    error: NonEmpty | None = None


class CaseResult(ContractModel):
    case: NonEmpty
    result: CaseOutcome
    # The first expectation that did not hold (failed), or the error that stopped the case
    # before it tested anything (not_run).
    why: NonEmpty | None = None


SCENARIOS_DIR = Path("rules") / "scenarios"


# The pack's scenarios, by the GitHub feature each validates; one per feature, so which scenario
# judges a rule never depends on file order.
def load_scenarios(root: Path) -> Mapping[str, RuleScenario]:
    found: dict[str, RuleScenario] = {}
    for path in sorted((root / SCENARIOS_DIR).glob("*.yaml")):
        where = (SCENARIOS_DIR / path.name).as_posix()
        try:
            scenario = RuleScenario.model_validate(yaml.safe_load(path.read_text("utf-8")))
        except yaml.YAMLError as error:
            raise ConfigError(f"{where} is not YAML: {error}") from None
        except ValidationError as error:
            raise ConfigError(f"{where}: {describe_validation_error(error)}") from None
        feature = scenario.applies_to.github_feature
        if feature in found:
            raise ConfigError(f"{where}: {feature} already has {found[feature].id}")
        found[feature] = scenario
    return found


# What the Scenario Agent is given (ADR-065): the rule, and the pack's scenario closest to it as
# an example of the form. The rule's form came from source data, so it reaches the model quoted.
class ScenarioTask(ContractModel):
    rule: RuleRef
    github_feature: NonEmpty
    lowering: Lowering
    form: dict[NonEmpty, JsonValue]
    github_lowering: dict[NonEmpty, JsonValue]
    example: RuleScenario | None = None


class ScenarioDraft(ContractModel):
    schema_version: ClassVar[str] = "1.1.0"
    scenario: RuleScenario | None = None
    # Why no scenario: the feature has no behaviour the sandbox steps can show.
    reason: Annotated[str, Field(min_length=1, max_length=500)]
