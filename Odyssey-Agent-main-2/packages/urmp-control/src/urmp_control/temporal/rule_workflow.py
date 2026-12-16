from datetime import timedelta

from temporalio import workflow
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from urmp_contracts.human import Abort, HumanAnswer, Reminder
    from urmp_contracts.rule_validation import (
        ApproveRuleVersion,
        ApproveScenario,
        DecideRule,
        PreparedValidation,
        PromotedRule,
        PromoteRuleInput,
        RecordValidation,
        RevalidatedRule,
        RevalidateRuleInput,
        RunSandbox,
        SandboxRun,
        SealSandbox,
        SeededRules,
        SeedRulesInput,
        ValidateRuleInput,
        ValidationReport,
        validation_run_id,
        validation_workflow_id,
    )
    from urmp_contracts.rules import RuleRef

    from urmp_control.temporal.human import APPROVE, HumanGate
    from urmp_control.temporal.workflows import (
        REJECT,
        SEND_REMINDER,
        _as_update,
        _ignored,
        _options,
    )

# The ValidateRule workflow (doc 10, 11.3; ADR-065): a learned rule's behavioural check in the
# sandbox org. The scenario is prepared (the pack's, else the Scenario Agent's); a rule approver
# approves it; the system seals and approves the sandbox manifest of exactly its steps; the steps
# run as the sandbox principal; the cases are judged and the rule moves to pending_approval or
# rejected. It runs on its own: the migration run that learned the rule does not wait for it.
PREPARE_VALIDATION = "prepare_validation"
SEAL_SANDBOX = "seal_sandbox"
RUN_SANDBOX = "run_sandbox"
RECORD_VALIDATION = "record_validation"
# After the sandbox passed, a rule approver decides (doc 10, 11.4; ADR-066).
APPROVAL_PATCH = "rule-approval"
# A rule validated before, whose validation ended unanswered, goes straight to its approval.
RESUME_PATCH = "rule-approval-resumed"
DECIDE_RULE = "decide_rule"


def scenario_key(task: ValidateRuleInput) -> str:
    return f"scenario:{task.rule}"


def rule_key(task: ValidateRuleInput) -> str:
    return f"rule:{task.rule}"


def _story(prepared: PreparedValidation) -> list[str]:
    chosen = prepared.chosen
    if chosen is None:
        return [f"Rule {prepared.rule}: cannot be validated yet: {prepared.cannot_run}"]
    scenario = chosen.scenario
    who = "the pack" if chosen.origin == "pack" else "the Scenario Agent (AI)"
    lines = [
        f"Rule {prepared.rule}: scenario {scenario.id}@{scenario.version} from {who}, "
        f"{len(prepared.steps)} sandbox steps; a rule approver approves it before it runs.",
    ]
    running = {step.case for step in prepared.steps}
    lines += [f"  case {case.name}: {case.proves}" for case in scenario.cases
              if case.name in running]  # fmt: skip
    return lines


@workflow.defn(name="ValidateRule")
class ValidateRule:
    @workflow.init
    def __init__(self, task: ValidateRuleInput) -> None:
        self._gate = HumanGate(task.started_by, task.roles)
        self._task = task
        self._prepared: PreparedValidation | None = None
        self._report: ValidationReport | None = None
        self._story: list[str] = []

    @workflow.run
    async def run(self, task: ValidateRuleInput) -> ValidationReport:
        options = _options(task.timeouts)
        prepared = await workflow.execute_activity(
            PREPARE_VALIDATION, task, result_type=PreparedValidation,
            summary=f"Prepare the sandbox scenario for {task.rule} (rule, AI if no scenario)",
            **options,
        )  # fmt: skip
        self._prepared = prepared
        resumed, scenario_by = prepared.awaiting_approval, prepared.scenario_by
        if resumed is not None and scenario_by is not None and workflow.patched(RESUME_PATCH):
            self._story.append(f"Rule {task.rule}: validated before; only its approval is left.")
            waiting = ValidationReport(rule=task.rule, status="pending_approval", results=resumed)
            return await self._approve(task, waiting, scenario_by)
        self._story += _story(prepared)
        if prepared.cannot_run is not None or prepared.chosen is None:
            return ValidationReport(rule=task.rule, status="pending_validation",
                                    why=prepared.cannot_run)  # fmt: skip
        key = scenario_key(task)
        self._gate.open("rule", key, (APPROVE, REJECT))
        answer = await self._await_answer(task, key)
        if answer is None:
            return ValidationReport(rule=task.rule, status="pending_validation",
                                    why="the validation was aborted")  # fmt: skip
        self._story.append(f"Scenario {answer.choice} by {answer.by} (human)")
        if answer.choice != APPROVE:
            why = f"the scenario was rejected by {answer.by}" + (
                f": {answer.reason}" if answer.reason else ""
            )  # fmt: skip
            return ValidationReport(rule=task.rule, status="pending_validation", why=why)
        manifest_hash = await workflow.execute_activity(
            SEAL_SANDBOX, SealSandbox(prepared=prepared, approved_by=answer.by,
                                      approved_at=answer.at),
            result_type=str, summary="Seal the sandbox manifest (rule, system-approved)",
            **options,
        )  # fmt: skip
        ran = await workflow.execute_activity(
            RUN_SANDBOX, RunSandbox(tenant=task.tenant, run_id=task.run_id,
                                    manifest_hash=manifest_hash, steps=prepared.steps),
            result_type=SandboxRun, summary=f"Run {len(prepared.steps)} sandbox steps (rule)",
            **options,
        )  # fmt: skip
        report: ValidationReport = await workflow.execute_activity(
            RECORD_VALIDATION, RecordValidation(prepared=prepared, outcomes=ran.outcomes,
                                                at=workflow.now()),
            result_type=ValidationReport, summary="Judge the cases and record them (rule)",
            **options,
        )  # fmt: skip
        self._story.append(f"Rule {task.rule}: {report.status.replace('_', ' ')}")
        self._story += [
            f"  {r.case}: {r.result}" + (f" ({r.why})" if r.why else "") for r in report.results
        ]
        if report.status != "pending_approval" or not workflow.patched(APPROVAL_PATCH):
            return report
        return await self._approve(task, report, answer.by)

    # Doc 10, 11.4 (ADR-066): a rule approver who did not approve the scenario approves or
    # rejects the validated rule, with its results in view.
    async def _approve(
        self, task: ValidateRuleInput, report: ValidationReport, scenario_by: str
    ) -> ValidationReport:
        self._report = report
        key = rule_key(task)
        self._gate.open("rule", key, (APPROVE, REJECT), excluded=(scenario_by,))
        self._story.append(
            f"Rule {task.rule}: waits for a rule approver other than {scenario_by} (human)"
        )
        answer = await self._await_answer(task, key)
        if answer is None:
            return report.model_copy(update={"why": "the approval was aborted"})
        decided: ValidationReport = await workflow.execute_activity(
            DECIDE_RULE,
            DecideRule(tenant=task.tenant, run_id=task.run_id, rule=task.rule,
                       choice="approve" if answer.choice == APPROVE else "reject",
                       by=answer.by, at=answer.at, reason=answer.reason),
            result_type=ValidationReport, summary="Record the rule approver's answer (human)",
            **_options(task.timeouts),
        )  # fmt: skip
        replaced = f"; it replaces {decided.replaced}" if decided.replaced else ""
        why = f": {answer.reason}" if answer.reason else ""
        self._story.append(
            f"Rule {task.rule}: {decided.status} by {answer.by} (human){why}{replaced}"
        )
        return decided.model_copy(update={"results": report.results})

    async def _await_answer(self, task: ValidateRuleInput, key: str) -> HumanAnswer | None:
        def settled() -> bool:
            return self._gate.aborted is not None or self._gate.answered("rule", key) is not None

        number = 0
        while not settled():
            try:
                await workflow.wait_condition(
                    settled, timeout=timedelta(seconds=task.reminder_seconds)
                )
            except TimeoutError:
                number += 1
                reminder = Reminder(tenant=task.tenant, run_id=task.run_id, kind="rule",
                                    keys=(key,), number=number)  # fmt: skip
                try:
                    await workflow.execute_activity(
                        SEND_REMINDER, reminder, result_type=int, **_options(task.timeouts)
                    )
                except ActivityError:
                    workflow.logger.warning("reminder failed run_id=%s", task.run_id)
        return None if self._gate.aborted is not None else self._gate.answered("rule", key)

    @workflow.update(name="approve_scenario")
    def approve_scenario(self, update: ApproveScenario) -> HumanAnswer:
        key = f"scenario:{update.rule_id}@{update.version}"
        return _as_update(
            lambda: self._gate.answer(
                "rule", key, update.choice, update.by, workflow.now(), update.reason
            )
        )

    @workflow.update(name="approve_rule")
    def approve_rule(self, update: ApproveRuleVersion) -> HumanAnswer:
        key = f"rule:{update.rule_id}@{update.version}"
        return _as_update(
            lambda: self._gate.answer(
                "rule", key, update.choice, update.by, workflow.now(), update.reason
            )
        )

    # What a rule approver decides on: the rule's cases and results, once the sandbox passed.
    @workflow.query(name="pending_rule")
    def pending_rule(self) -> ValidationReport | None:
        if self._report is None or self._gate.answered("rule", rule_key(self._task)):
            return None
        return self._report

    @workflow.signal(name="abort")
    def abort(self, signal: Abort) -> None:
        if not self._gate.abort(signal):
            _ignored("abort")

    @workflow.query(name="story")
    def story(self) -> tuple[str, ...]:
        return tuple(self._story)

    @workflow.query(name="pending_scenario")
    def pending_scenario(self) -> PreparedValidation | None:
        if self._prepared is None or self._gate.answered("rule", scenario_key(self._task)):
            return None
        return self._prepared if self._prepared.chosen is not None else None


# A new version's validation, started on its own and left running when its starter ends.
async def _start_validation(task: PromoteRuleInput | SeedRulesInput, rule: RuleRef) -> str:
    child = validation_run_id(task.run_id, rule)
    workflow_id = validation_workflow_id(task.tenant, child)
    validation = ValidateRuleInput(
        tenant=task.tenant, run_id=child, rule=rule, pack=task.pack,
        workflow_id=workflow_id, origin_run_id=task.run_id, started_by=task.started_by,
        roles=task.roles, timeouts=task.timeouts, reminder_seconds=task.reminder_seconds,
    )  # fmt: skip
    await workflow.start_child_workflow(
        ValidateRule.run, validation, id=workflow_id,
        parent_close_policy=workflow.ParentClosePolicy.ABANDON,
    )  # fmt: skip
    return workflow_id


# Promotion to global (doc 10, 11.4; ADR-066): an operator's opt-in. The global version is
# stored and its own validation starts on its own, through a rule approver like any rule.
PROMOTE_RULE = "promote_rule"


@workflow.defn(name="PromoteRule")
class PromoteRule:
    @workflow.run
    async def run(self, task: PromoteRuleInput) -> PromotedRule:
        promoted: PromotedRule = await workflow.execute_activity(
            PROMOTE_RULE, task, result_type=PromotedRule,
            summary=f"Promote {task.rule} to global, if it holds no tenant names (rule)",
            **_options(task.timeouts),
        )  # fmt: skip
        if promoted.rule is None:
            return promoted
        return promoted.model_copy(
            update={"validation": await _start_validation(task, promoted.rule)}
        )


# A rejected version validated again under a changed pack (doc 10, 11.4; ADR-066): the same
# content as the next version, through the sandbox and a rule approver like any rule.
REVALIDATE_RULE = "revalidate_rule"


@workflow.defn(name="RevalidateRule")
class RevalidateRule:
    @workflow.run
    async def run(self, task: RevalidateRuleInput) -> RevalidatedRule:
        again: RevalidatedRule = await workflow.execute_activity(
            REVALIDATE_RULE, task, result_type=RevalidatedRule,
            summary=f"Store {task.rule} again as a new version, if the pack changed (rule)",
            **_options(task.timeouts),
        )  # fmt: skip
        if again.rule is None:
            return again
        return again.model_copy(update={"validation": await _start_validation(task, again.rule)})


# Seeding the library from the pack (doc 10, 11.4; ADR-066): each seed waiting for validation
# gets its own ValidateRule, through a rule approver like any rule.
SEED_RULES = "seed_rules"


@workflow.defn(name="SeedRules")
class SeedRules:
    @workflow.run
    async def run(self, task: SeedRulesInput) -> SeededRules:
        seeded: SeededRules = await workflow.execute_activity(
            SEED_RULES, task, result_type=SeededRules,
            summary="Store the pack's seed rules in the library (rule, no AI)",
            **_options(task.timeouts),
        )  # fmt: skip
        started = [await _start_validation(task, rule) for rule in seeded.waiting]
        return seeded.model_copy(update={"validations": tuple(started)})
