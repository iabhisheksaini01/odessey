from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, Field, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.digest import sha256_hex
from urmp_contracts.discovery import ActivityTimeouts
from urmp_contracts.human import MAX_REASON, Principal, RoleGrants
from urmp_contracts.ids import NonEmpty, RunId, Sha256Digest, Slug
from urmp_contracts.mapping_proposals import DecidedMapping
from urmp_contracts.rule_scenarios import CaseResult, ChosenScenario, SandboxStep, StepOutcome
from urmp_contracts.rules import RuleRef, RuleStatus

# The ValidateRule workflow (doc 10, 11.3; ADR-065): a learned rule's behavioural check in the
# sandbox org, as a run of its own. A rule approver approves the scenario before it runs; the
# sandbox manifest is then sealed and approved by the system, since the gateway keeps sandbox
# principals in the sandbox org.

# Approves sandbox manifests: the human gate is the scenario's approval, before sealing.
SANDBOX_APPROVER = "system:rule-sandbox"
# Starts validations from a migration run; never a person, so no person is the starter.
RULE_LEARNING = "system:rule-learning"


# A validation run of its own, named by the migration run and the rule it validates.
def validation_run_id(origin_run_id: str, rule: RuleRef) -> str:
    return f"run_{sha256_hex(f'{origin_run_id}\n{rule}'.encode())[:12]}"


def validation_workflow_id(tenant: str, run_id: str) -> str:
    return f"{tenant}.{run_id}.validate-rule"


# A migration run's pending rules become rule versions (generate_rule, no model call).
class GenerateRules(ContractModel):
    tenant: Slug
    run_id: RunId
    pack: NonEmpty
    mappings: tuple[DecidedMapping, ...]


class GeneratedRules(ContractModel):
    rules: tuple[RuleRef, ...] = ()
    # Mappings that could not become a rule, and why, for the story.
    skipped: tuple[NonEmpty, ...] = ()


class ValidateRuleInput(ContractModel):
    tenant: Slug
    run_id: RunId
    rule: RuleRef
    pack: NonEmpty
    workflow_id: NonEmpty
    # The migration run whose approved mapping the rule came from, when there is one.
    origin_run_id: RunId | None = None
    started_by: Principal
    roles: RoleGrants
    timeouts: ActivityTimeouts
    reminder_seconds: Annotated[int, Field(gt=0)]


# The scenario and the steps it renders to, or why the rule cannot be validated yet: no scenario
# for its GitHub feature and none the Scenario Agent could write, an actor the sandbox lacks, or
# a setting the scenario reads that the rule does not have.
class PreparedValidation(ContractModel):
    tenant: Slug
    run_id: RunId
    rule: RuleRef
    chosen: ChosenScenario | None = None
    steps: tuple[SandboxStep, ...] = ()
    cannot_run: Annotated[str, Field(min_length=1, max_length=MAX_REASON)] | None = None
    # A version validated already, whose validation ended before a rule approver answered
    # (ADR-066): who approved its scenario and the results on record, for the approval alone.
    awaiting_approval: tuple[CaseResult, ...] | None = None
    scenario_by: Principal | None = None

    @model_validator(mode="after")
    def _runnable_or_why_not(self) -> Self:
        runnable = self.chosen is not None and bool(self.steps)
        resumed = self.awaiting_approval is not None and self.scenario_by is not None
        if (self.cannot_run is None) != (runnable or resumed):
            raise ValueError(
                "a prepared validation has a scenario and steps, results awaiting approval, "
                "or says why not"
            )
        return self


class ApproveScenario(ContractModel):
    rule_id: NonEmpty
    version: Annotated[int, Field(ge=1)]
    choice: Literal["approve", "reject"]
    by: Principal
    reason: Annotated[str, Field(min_length=1, max_length=MAX_REASON)] | None = None


# A rule approver's answer on a validated rule (doc 10, 11.4; ADR-066): approving makes it
# usable at its scope; rejecting says why, for whoever learns the next version.
class ApproveRuleVersion(ApproveScenario):
    @model_validator(mode="after")
    def _rejection_says_why(self) -> Self:
        if self.choice == "reject" and self.reason is None:
            raise ValueError("rejecting a rule needs a reason")
        return self


class DecideRule(ContractModel):
    tenant: Slug
    run_id: RunId
    rule: RuleRef
    choice: Literal["approve", "reject"]
    by: Principal
    at: AwareDatetime
    reason: Annotated[str, Field(min_length=1, max_length=MAX_REASON)] | None = None


class SealSandbox(ContractModel):
    prepared: PreparedValidation
    approved_by: Principal
    approved_at: AwareDatetime


class RunSandbox(ContractModel):
    tenant: Slug
    run_id: RunId
    manifest_hash: Sha256Digest
    steps: tuple[SandboxStep, ...]


class SandboxRun(ContractModel):
    outcomes: tuple[StepOutcome, ...]


class RecordValidation(ContractModel):
    prepared: PreparedValidation
    outcomes: tuple[StepOutcome, ...]
    at: AwareDatetime


class ValidationReport(ContractModel):
    rule: RuleRef
    status: RuleStatus
    results: tuple[CaseResult, ...] = ()
    why: NonEmpty | None = None
    # Set once a rule approver answered: who, and the older version it replaced, if any.
    decided_by: Principal | None = None
    replaced: RuleRef | None = None


# Promotion of an approved tenant rule to global (doc 10, 11.4; ADR-066): opt-in, refused while
# the rule holds any of the tenant's names, and validated and approved again at its new scope.
class PromoteRuleInput(ContractModel):
    tenant: Slug
    run_id: RunId
    rule: RuleRef
    pack: NonEmpty
    workflow_id: NonEmpty
    started_by: Principal
    roles: RoleGrants
    timeouts: ActivityTimeouts
    reminder_seconds: Annotated[int, Field(gt=0)]


class PromotedRule(ContractModel):
    source: RuleRef
    rule: RuleRef | None = None
    refused: Annotated[str, Field(min_length=1, max_length=MAX_REASON)] | None = None
    # The validation of the global version, started on its own.
    validation: NonEmpty | None = None


def promotion_workflow_id(tenant: str, run_id: str) -> str:
    return f"{tenant}.{run_id}.promote-rule"


# Validating a version again that its own cases rejected, once the pack changed since (a map or
# a scenario fixed; doc 10, 11.4; ADR-066). The same content is stored as the next version and
# validated and approved like any rule; the rejected version and its record stay.
class RevalidateRuleInput(PromoteRuleInput):
    pass


class RevalidatedRule(PromotedRule):
    pass


def revalidation_workflow_id(tenant: str, run_id: str) -> str:
    return f"{tenant}.{run_id}.revalidate-rule"


# Seeding the library from the pack (doc 10, 11.4; ADR-066): each seed is stored at scope global,
# pending validation, and validated like any rule. Seeding again adds nothing new.
class SeedRulesInput(ContractModel):
    tenant: Slug
    run_id: RunId
    pack: NonEmpty
    workflow_id: NonEmpty
    started_by: Principal
    roles: RoleGrants
    timeouts: ActivityTimeouts
    reminder_seconds: Annotated[int, Field(gt=0)]


class SeededRules(ContractModel):
    # Seed versions waiting for validation, each with the workflow validating it.
    waiting: tuple[RuleRef, ...] = ()
    validations: tuple[NonEmpty, ...] = ()
    # Seeds already past validation, as rule@version: status.
    settled: tuple[NonEmpty, ...] = ()


def seeding_workflow_id(tenant: str, run_id: str) -> str:
    return f"{tenant}.{run_id}.seed-rules"
