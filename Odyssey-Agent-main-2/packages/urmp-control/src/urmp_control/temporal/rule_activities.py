import logging
from collections.abc import Callable, Sequence
from typing import Any

from temporalio import activity
from urmp_contracts.digest import canonical_json, sha256_digest
from urmp_contracts.errors import ConfigError
from urmp_contracts.human import MAX_REASON
from urmp_contracts.manifests import Manifest, ManifestOperation
from urmp_contracts.rule_scenarios import (
    CaseResult,
    ChosenScenario,
    RuleScenario,
    ScenarioDraft,
    ScenarioTask,
    load_scenarios,
)
from urmp_contracts.rule_validation import (
    SANDBOX_APPROVER,
    DecideRule,
    GeneratedRules,
    GenerateRules,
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
)
from urmp_contracts.rules import (
    EMBED_DIMENSIONS,
    RuleEmbedding,
    RuleOrigin,
    RuleRef,
    RuleValidation,
    RuleVersion,
    load_seed_rules,
)
from urmp_contracts.runs import RunRecord, endpoint, endpoint_org, pinned_pack

from urmp_control.agents.catalog import catalog_entry
from urmp_control.agents.mapping import MAPPING_AGENT
from urmp_control.agents.prompts import get_prompt
from urmp_control.agents.scenario_writer import SCENARIO_WRITER, scenario_writer_spec
from urmp_control.engines.rule_learning import (
    GLOBAL_SCOPE,
    form_evidence,
    learned_rule,
    promoted_rule,
    tenant_values,
    unlearnable,
    version_for,
)
from urmp_control.engines.rule_search import EVIDENCE_VERSION, evidence_digest, rule_evidence
from urmp_control.engines.sandbox import (
    Lower,
    SandboxPlace,
    ScenarioError,
    judge,
    pack_scenario,
    rule_feature,
    sandbox_repo,
    sandbox_steps,
    validated_status,
)
from urmp_control.llm.types import CallContext
from urmp_control.rule_validation import lower_for_sandbox, run_steps
from urmp_control.temporal.activities import RULE_SEARCH, DiscoveryActivities, _reported

logger = logging.getLogger(__name__)

# generate_rule and validate_rule_in_sandbox (doc 10, 11.3; ADR-065) as activities. They share
# the discovery worker's dependencies; the subclass reuses its checks, map loading and agent
# runner, and registers only these.
RULE_KIND = "mapping"


class RuleActivities(DiscoveryActivities):
    def all(self) -> Sequence[Callable[..., Any]]:
        return (
            self.generate_rules,
            self.prepare_validation,
            self.seal_sandbox,
            self.run_sandbox,
            self.record_validation,
            self.decide_rule,
            self.promote_rule,
            self.revalidate_rule,
            self.seed_rules,
        )

    # Promotion to global (doc 10, 11.4; ADR-066): an approved tenant rule whose form, lowering
    # and signature hold none of the tenant's names becomes a global version, waiting for its
    # own validation. Refusals count the names, never print them.
    @activity.defn(name="promote_rule")
    async def promote_rule(self, task: PromoteRuleInput) -> PromotedRule:
        with _reported():
            deps = self.deps
            self._check(task.tenant, task.pack)
            store = deps.rules.store
            stored = await store.get(task.rule)
            if stored is None or stored.status != "approved":
                status = stored.status if stored else "not in the rule library"
                return PromotedRule(source=task.rule, refused=f"{task.rule} is {status}")
            if stored.rule.scope == GLOBAL_SCOPE:
                return PromotedRule(source=task.rule, refused=f"{task.rule} is global already")
            names = await deps.entities.known_names(task.tenant)
            names |= {task.tenant, endpoint_org(deps.source), endpoint_org(deps.target)}
            held = tenant_values(stored.rule, names)
            if held:
                why = (f"{task.rule} still holds {len(held)} of this tenant's names in its form, "
                       "lowering or signature; write them out of the rule first")  # fmt: skip
                return PromotedRule(source=task.rule, refused=why)
            promoted = promoted_rule(stored.rule, 1)
            promoted = version_for(promoted, await store.versions(promoted.rule_id))
            await store.add(promoted)
            await self._embed(task.tenant, task.run_id, promoted.rule_id, promoted.version,
                              promoted.evidence)  # fmt: skip
            ref = RuleRef(rule_id=promoted.rule_id, version=promoted.version)
            logger.info("rule promoted source=%s global=%s", task.rule, ref)
            return PromotedRule(source=task.rule, rule=ref)

    # A version its own cases rejected, validated again as the next version once the pack it
    # was validated under changed (doc 10, 11.4; ADR-066). A rule approver's rejection stands,
    # and so does a rejection under the same pack: it would see the same again.
    @activity.defn(name="revalidate_rule")
    async def revalidate_rule(self, task: RevalidateRuleInput) -> RevalidatedRule:
        with _reported():
            deps = self.deps
            self._check(task.tenant, task.pack)
            store = deps.rules.store

            def refused(why: str) -> RevalidatedRule:
                return RevalidatedRule(source=task.rule, refused=why[:MAX_REASON])

            stored = await store.get(task.rule)
            if stored is None:
                return refused(f"{task.rule} is not in the rule library")
            if stored.status != "rejected":
                return refused(f"{task.rule} is {stored.status}; only a rejected version is "
                               "validated again (a pending one: validate-rule)")  # fmt: skip
            last = await store.last_validation(task.rule)
            if last is None:
                return refused(f"{task.rule} has no sandbox run on record")
            if not any(result == "failed" for _, result in last.cases):
                return refused(f"a rule approver rejected {task.rule} after its cases passed; "
                               "that answer stands")  # fmt: skip
            if last.pack == pinned_pack(deps.pack.ref, deps.pack.digest):
                return refused(f"{task.rule} was rejected under this same pack; fix the map or "
                               "scenario it failed on first")  # fmt: skip
            versions = await store.versions(task.rule.rule_id)
            rule = stored.rule.model_copy(
                update={"version": max(v.rule.version for v in versions) + 1}
            )
            await store.add(rule)
            await self._embed(task.tenant, task.run_id, rule.rule_id, rule.version, rule.evidence)
            ref = RuleRef(rule_id=rule.rule_id, version=rule.version)
            logger.info("rule revalidated source=%s version=%s", task.rule, ref)
            return RevalidatedRule(source=task.rule, rule=ref)

    # The pack's seed rules into the library (doc 10, 11.4; ADR-066): global, tenant-free, each
    # with its search vector. A seed already stored is reused, so seeding again adds nothing.
    @activity.defn(name="seed_rules")
    async def seed_rules(self, task: SeedRulesInput) -> SeededRules:
        with _reported():
            deps = self.deps
            self._check(task.tenant, task.pack)
            store = deps.rules.store
            origin = RuleOrigin(agent="rule_seed", run_id=task.run_id, model="none",
                                prompt_version=f"seed@{deps.pack.version}")  # fmt: skip
            waiting, settled = [], []
            for seed in load_seed_rules(deps.pack.root):
                evidence = form_evidence(seed.kind, seed.source_signature, seed.emit)
                rule = RuleVersion(
                    rule_id=seed.rule_id, version=1, kind=seed.kind,
                    source_signature=seed.source_signature,
                    provider_pair=deps.rules.provider_pair, scope=GLOBAL_SCOPE, emit=seed.emit,
                    lowering=seed.lowering, origin=origin, evidence=evidence,
                )  # fmt: skip
                rule = version_for(rule, await store.versions(rule.rule_id))
                await store.add(rule)
                ref = RuleRef(rule_id=rule.rule_id, version=rule.version)
                stored = await store.get(ref)
                if stored is not None and stored.status != "pending_validation":
                    settled.append(f"{ref}: {stored.status}")
                    continue
                await self._embed(task.tenant, task.run_id, rule.rule_id, rule.version, evidence)
                waiting.append(ref)
            logger.info("rules seeded run_id=%s waiting=%d settled=%d", task.run_id,
                        len(waiting), len(settled))  # fmt: skip
            return SeededRules(waiting=tuple(waiting), settled=tuple(settled))

    # A rule approver's answer on a validated rule (doc 10, 11.4; ADR-066). Approving deprecates
    # the older approved version of the rule at the same scope, naming this one its successor.
    # A retry finds the rule already decided and changes nothing.
    @activity.defn(name="decide_rule")
    async def decide_rule(self, task: DecideRule) -> ValidationReport:
        with _reported():
            store = self.deps.rules.store
            self._check(task.tenant)
            stored = await store.get(task.rule)
            if stored is None:
                raise ConfigError(f"{task.rule} is not in the rule library")
            replaced: RuleRef | None = None
            if stored.status == "pending_approval":
                if task.choice == "approve":
                    await store.set_status(task.rule, "approved", approved_by=task.by, at=task.at)
                else:
                    await store.set_status(task.rule, "rejected")
            if task.choice == "approve":
                for older in await store.versions(task.rule.rule_id):
                    rule = older.rule
                    if (older.status == "approved" and rule.version < task.rule.version
                            and rule.scope == stored.rule.scope):  # fmt: skip
                        replaced = RuleRef(rule_id=rule.rule_id, version=rule.version)
                        await store.deprecate(replaced, task.rule)
            decided = await store.get(task.rule)
            status = decided.status if decided is not None else stored.status
            logger.info("rule decided rule=%s choice=%s status=%s replaced=%s", task.rule,
                        task.choice, status, replaced)  # fmt: skip
            return ValidationReport(rule=task.rule, status=status, why=task.reason,
                                    decided_by=task.by, replaced=replaced)  # fmt: skip

    # Pending rules a human approved become rule versions, with their search vector. Storing
    # one again is a no-op, so a retry adds nothing.
    @activity.defn(name="generate_rules")
    async def generate_rules(self, task: GenerateRules) -> GeneratedRules:
        with _reported():
            deps = self.deps
            self._check(task.tenant, task.pack)
            library = deps.rules
            prompt = get_prompt(deps.pack, MAPPING_AGENT).version
            model = catalog_entry(MAPPING_AGENT).model_alias
            refs, skipped = [], []
            for mapping in task.mappings:
                why = unlearnable(mapping)
                item = await deps.entities.find_item(
                    task.tenant, task.run_id, mapping.proposed.item
                )
                if why is None and item is None:
                    why = f"{mapping.proposed.item.id} is no longer in the mapping queue"
                if why is not None or item is None:
                    skipped.append(why or "no item")
                    continue
                signature = item.issue.source_signature
                evidence = rule_evidence(item.entity, signature, item.issue.item)
                rule = learned_rule(
                    mapping, entity=item.entity, emitted=item.issue.emitted, tenant=task.tenant,
                    run_id=task.run_id,
                    provider_pair=library.provider_pair, prompt_version=prompt,
                    model_alias=model, evidence=evidence, version=1,
                )  # fmt: skip
                rule = version_for(rule, await library.store.versions(rule.rule_id))
                await library.store.add(rule)
                await self._embed(task.tenant, task.run_id, rule.rule_id, rule.version, evidence)
                refs.append(RuleRef(rule_id=rule.rule_id, version=rule.version))
            logger.info(
                "rules generated run_id=%s rules=%d skipped=%d",
                task.run_id,
                len(refs),
                len(skipped),
            )
            return GeneratedRules(rules=tuple(refs), skipped=tuple(skipped))

    async def _embed(
        self, tenant: str, run_id: str, rule_id: str, version: int, evidence: str
    ) -> None:
        deps = self.deps
        model = deps.llm.embed_model
        if model is None:
            return
        call = CallContext(tenant=tenant, run_id=run_id, agent=RULE_SEARCH,
                           invocation_id=f"rules:{rule_id}@{version}",
                           prompt_version=EVIDENCE_VERSION)  # fmt: skip
        (vector,) = await deps.llm.embed([evidence], call, EMBED_DIMENSIONS)
        await deps.rules.store.save_embedding(RuleEmbedding(
            rule_id=rule_id, version=version, model=model, vector=vector,
            text_sha256=evidence_digest(evidence),
        ))  # fmt: skip

    # The validation run is recorded, its scenario chosen (the pack's, else the Scenario
    # Agent's) and rendered for this run's sandbox repository. Anything that stops it running is
    # said in cannot_run, and the rule stays pending_validation.
    @activity.defn(name="prepare_validation")
    async def prepare_validation(self, task: ValidateRuleInput) -> PreparedValidation:
        with _reported():
            deps = self.deps
            self._check(task.tenant, task.pack)
            sandbox = deps.foundation.sandbox_org
            await deps.runs.start(RunRecord(
                tenant=task.tenant, run_id=task.run_id,
                source=endpoint("rule-library", task.tenant),
                target=endpoint("github", sandbox or "unset"),
                skill_pack=pinned_pack(deps.pack.ref, deps.pack.digest),
                started_by=task.started_by, workflow_id=task.workflow_id,
                kind="rule_validation",
            ))  # fmt: skip

            def stopped(why: str) -> PreparedValidation:
                return PreparedValidation(tenant=task.tenant, run_id=task.run_id,
                                          rule=task.rule, cannot_run=why[:500])  # fmt: skip

            stored = await deps.rules.store.get(task.rule)
            if stored is None:
                return stopped(f"{task.rule} is not in the rule library")
            # Validated already, its own validation ended before a rule approver answered: only
            # the approval is left, on the results recorded (ADR-066).
            if stored.status == "pending_approval":
                last = await deps.rules.store.last_validation(task.rule)
                if last is None:
                    return stopped(f"{task.rule} waits for approval but has no validation run")
                results = tuple(
                    CaseResult.model_validate(
                        {"case": scenario.rsplit("#", 1)[-1], "result": result}
                    )
                    for scenario, result in last.cases
                )
                return PreparedValidation(tenant=task.tenant, run_id=task.run_id,
                                          rule=task.rule, awaiting_approval=results,
                                          scenario_by=last.scenario_by)  # fmt: skip
            if stored.status != "pending_validation":
                return stopped(f"{task.rule} is {stored.status}, not waiting for validation")
            if sandbox is None:
                return stopped("the profile names no sandbox org")
            chosen = await self._scenario(task, stored.rule)
            if isinstance(chosen, str):
                return stopped(chosen)
            await deps.rules.store.save_validation_run(task.tenant, task.run_id, chosen)
            place = SandboxPlace(org=sandbox, repo=sandbox_repo(stored.rule, task.run_id))
            form = stored.rule.emit.get("proposed_ir")
            maps, version = self._github_maps(), deps.pack.version
            try:
                steps = sandbox_steps(
                    chosen.scenario, form if isinstance(form, dict) else {}, place, task.run_id,
                    lambda where: lower_for_sandbox(stored.rule, where, maps, version),
                )  # fmt: skip
            except ScenarioError as error:
                return stopped(f"{chosen.scenario.id} cannot run for {task.rule}: {error}")
            logger.info("validation prepared run_id=%s rule=%s scenario=%s steps=%d",
                        task.run_id, task.rule, chosen.scenario.id, len(steps))  # fmt: skip
            return PreparedValidation(tenant=task.tenant, run_id=task.run_id, rule=task.rule,
                                      chosen=chosen, steps=steps)  # fmt: skip

    async def _scenario(self, task: ValidateRuleInput, rule: Any) -> ChosenScenario | str:
        deps = self.deps
        scenarios = load_scenarios(deps.pack.root)
        feature = rule_feature(rule)
        if rule.kind == "dag":
            return f"{task.rule} is an order rule: the planner checks it, not the sandbox"
        if feature is None:
            return f"{task.rule} names no GitHub feature to test"
        found: RuleScenario | None = pack_scenario(rule, scenarios)
        origin = "pack"
        if found is None:
            maps, version = self._github_maps(), deps.pack.version
            draft = await self._draft(
                task, rule, feature, scenarios,
                lambda where: lower_for_sandbox(rule, where, maps, version),
            )  # fmt: skip
            if draft.scenario is None:
                return draft.reason
            found, origin = draft.scenario, "agent"
        digest = sha256_digest(canonical_json(found.model_dump(mode="json")))
        return ChosenScenario.model_validate(
            {"rule": task.rule, "scenario": found, "origin": origin, "scenario_sha256": digest}
        )

    # Asked once per validation run: a retry gets the saved draft.
    async def _draft(
        self, task: ValidateRuleInput, rule: Any, feature: str, scenarios: Any, lower: Lower
    ) -> ScenarioDraft:
        deps = self.deps
        key = str(task.rule)
        stored = await deps.runs.find_output(task.tenant, task.run_id, SCENARIO_WRITER, key)
        if stored is not None:
            return ScenarioDraft.model_validate(stored)
        example = next(iter(scenarios.values()), None)
        form = rule.emit.get("proposed_ir")
        lowering = rule.emit.get("github_lowering")
        brief = ScenarioTask(
            rule=task.rule, github_feature=feature, lowering=rule.lowering,
            form=form if isinstance(form, dict) else {},
            github_lowering=lowering if isinstance(lowering, dict) else {}, example=example,
        )  # fmt: skip
        asked = await self._ask_summary_agent(
            task.tenant, task.run_id, scenario_writer_spec(brief, lower), ScenarioDraft, key, brief
        )
        if not isinstance(asked.output, ScenarioDraft):
            raise ConfigError(f"scenario agent returned a {type(asked.output).__name__}")
        await deps.runs.save_output(task.tenant, task.run_id, SCENARIO_WRITER, key,
                                    asked.output.model_dump(mode="json"))  # fmt: skip
        return asked.output

    # The rule approver approved the scenario; the system seals and approves the manifest of
    # exactly the rendered steps, and the gateway runs nothing else (ADR-065).
    @activity.defn(name="seal_sandbox")
    async def seal_sandbox(self, task: SealSandbox) -> str:
        with _reported():
            deps = self.deps
            prepared = task.prepared
            self._check(prepared.tenant)
            await deps.rules.store.approve_validation_run(
                prepared.tenant, prepared.run_id, task.approved_by, task.approved_at
            )
            operations = tuple(
                ManifestOperation(
                    operation_id=step.operation_id,
                    tool=step.tool,
                    args_sha256=sha256_digest(canonical_json(step.args)),
                    kind=step.phase,
                    target=step.case,
                )
                for step in prepared.steps
            )
            manifest = Manifest(tenant=prepared.tenant, run_id=prepared.run_id, kind="sandbox",
                                operations=operations)  # fmt: skip
            await deps.runs.save_manifest(manifest)
            manifest_hash = manifest.manifest_hash()
            await deps.runs.approve_manifest(
                prepared.tenant, prepared.run_id, manifest_hash, SANDBOX_APPROVER
            )
            return manifest_hash

    # Every step through the gateway as the sandbox principal. The gateway keeps each step's
    # outcome by operation id, so a retry repeats no write.
    @activity.defn(name="run_sandbox")
    async def run_sandbox(self, task: RunSandbox) -> SandboxRun:
        with _reported():
            self._check(task.tenant)
            outcomes = await run_steps(
                self.deps.sessions, task.tenant, task.run_id, task.manifest_hash, task.steps
            )
            logger.info("sandbox ran run_id=%s steps=%d errors=%d", task.run_id, len(outcomes),
                        sum(1 for o in outcomes if o.error))  # fmt: skip
            return SandboxRun(outcomes=tuple(outcomes))

    # One validation per case; every case passed: pending_approval, any failed: rejected.
    @activity.defn(name="record_validation")
    async def record_validation(self, task: RecordValidation) -> ValidationReport:
        with _reported():
            deps = self.deps
            prepared = task.prepared
            self._check(prepared.tenant)
            if prepared.chosen is None:
                raise ConfigError("a validation that could not run has nothing to record")
            results = judge(prepared.steps, task.outcomes)
            scenario = prepared.chosen.scenario
            now = task.at
            for result in results:
                await deps.rules.store.record_validation(RuleValidation(
                    rule_id=prepared.rule.rule_id, version=prepared.rule.version,
                    sandbox_run_id=prepared.run_id,
                    scenario=f"{scenario.id}@{scenario.version}#{result.case}",
                    result=result.result, at=now,
                ))  # fmt: skip
            status, why = validated_status(results)
            stored = await deps.rules.store.get(prepared.rule)
            if stored is not None and stored.status == "pending_validation":
                await deps.rules.store.set_status(prepared.rule, status)
            await deps.runs.set_status(prepared.tenant, prepared.run_id, "completed")
            logger.info("rule validated run_id=%s rule=%s status=%s", prepared.run_id,
                        prepared.rule, status)  # fmt: skip
            return ValidationReport(rule=prepared.rule, status=status, results=results, why=why)
