import math
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest
from discovery_fakes import (
    DOMAINS,
    FOUNDATION,
    REGIONS,
    SCOPES,
    SOURCE_SKILLS,
    NoArtifacts,
    WithTopology,
    expected_domains,
    quoted_block,
)
from discovery_rig import discovery_gateway
from extraction_rig import PACK, REPO_SKILL
from gateway_fakes import SIGNING_KEY
from langgraph.checkpoint.memory import InMemorySaver
from llm_fakes import Embedder, Scripted
from llm_fakes import gateway as llm_gateway
from mcp_helpers import BASE, asgi_transport
from postgres_helpers import scratch_database
from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from rule_fakes import AT, OLD_PACK, RULE_EMIT, approve_rule, judged, library_rule, unit
from temporalio.testing import ActivityEnvironment
from urmp_contracts.discovery import (
    ActivityTimeouts,
    DiscoverDomainInput,
    DomainPlan,
    DomainTask,
    EntitySetRef,
    RunInput,
    entity_set_digest,
    invocation_id,
)
from urmp_contracts.human import RoleGrants
from urmp_contracts.mapping_proposals import (
    DecidedMapping,
    FindUnmapped,
    ProposedMapping,
    ProposeMapping,
)
from urmp_contracts.mapping_run import MappingIssue
from urmp_contracts.rule_validation import (
    DecideRule,
    PromotedRule,
    PromoteRuleInput,
    RevalidatedRule,
    RevalidateRuleInput,
    SeedRulesInput,
)
from urmp_contracts.rules import (
    RuleRef,
    RuleValidation,
    RuleVersion,
    load_seed_rules,
)
from urmp_contracts.runs import RunStatusChange, pinned_pack
from urmp_contracts.settings import AgentLimits
from urmp_contracts.unknowns import InvestigateUnknown, Unknown, unknown_id
from urmp_control.agents.domain_supervisor import DOMAIN_SUPERVISOR
from urmp_control.agents.mapping import EXAMPLES_ORIGIN
from urmp_control.discovery import ORG_SUPERVISOR, default_extraction_plan
from urmp_control.gateway_client import GatewaySessions
from urmp_control.llm.gateway import ChatProvider, EmbedProvider
from urmp_control.probes import MODE_PROBE
from urmp_control.storage.entities import PostgresEntityStore
from urmp_control.storage.execution import PostgresExecutionStore
from urmp_control.storage.migrations import apply_migrations
from urmp_control.storage.rules import PostgresRuleStore
from urmp_control.storage.runs import PostgresRunStore
from urmp_control.temporal.activities import DiscoveryActivities, DiscoveryDeps, RuleLibrary
from urmp_control.temporal.rule_activities import RuleActivities
from urmp_gateway.pipeline.ledger import InMemoryLedger

pytestmark = pytest.mark.integration

# The run record and the supervisors' plans as the activities store them (doc 10, 5.4;
# ADR-038), on a real Postgres. A stored plan is returned again, so a retry or a later round
# runs the plan the run started with.
Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]
TENANT = "contoso-poc"
SOURCE = REPO_SKILL.front_matter.provider
RUN = RunInput(
    tenant=TENANT,
    run_id="run_0007",
    scopes=({"project": "a"},),
    timeouts=ActivityTimeouts(attempt_seconds=60, total_seconds=120),
    started_by="user:starter-1",
    roles=RoleGrants(),
    reminder_seconds=60,
)
TASK = DomainTask(domain=REPO_SKILL.front_matter.domain, order=1, skills=(REPO_SKILL.ref,))


@pytest.fixture
async def pool() -> AsyncIterator[Pool]:
    with scratch_database() as dsn:
        opened: Pool = AsyncConnectionPool(dsn, min_size=1, max_size=2, open=False)
        await opened.open()
        async with opened.connection() as conn:
            await apply_migrations(conn)
        try:
            yield opened
        finally:
            await opened.close()


# Activities that call the gateway reach it in process through transport.
def activities(
    pool: Pool,
    transport: httpx2.AsyncBaseTransport | None = None,
    model: ChatProvider | None = None,
    embed: EmbedProvider | None = None,
) -> DiscoveryActivities:
    sessions = GatewaySessions(
        f"{BASE}/mcp",
        SIGNING_KEY,
        ttl_seconds=60,
        clock=lambda: datetime.now(UTC),
        timeout=httpx2.Timeout(1.0),
        transport=transport,
    )
    return DiscoveryActivities(
        DiscoveryDeps(
            tenant=TENANT,
            source_provider=SOURCE,
            pack=PACK,
            sessions=sessions,
            llm=llm_gateway(model or Scripted(), embed=embed),
            checkpointer=InMemorySaver(),
            entities=PostgresEntityStore(pool),
            limits=AgentLimits(),
            runs=PostgresRunStore(pool),
            source="azure-devops:contoso-source",
            target="github:contoso-target",
            regions=REGIONS,
            target_emu=False,
            foundation=FOUNDATION,
            artifacts=NoArtifacts(),
            domains=DOMAINS,
            rules=RuleLibrary(PostgresRuleStore(pool), "azure-devops->github"),
            execution=PostgresExecutionStore(pool),
        )
    )


async def rows(pool: Pool, sql: str) -> list[tuple[Any, ...]]:
    async with pool.connection() as conn:
        cursor = await conn.execute(sql.encode("utf-8"))
        return await cursor.fetchall()


async def test_run_is_recorded_with_its_pinned_pack_and_workflow(pool: Pool) -> None:
    env = ActivityEnvironment()
    env.info = replace(env.info, workflow_id="contoso-poc.run_0007.discover")
    acts = activities(pool)
    await env.run(acts.record_run, RUN)
    await env.run(
        acts.set_run_status, RunStatusChange(tenant=TENANT, run_id="run_0007", status="completed")
    )
    assert await rows(
        pool,
        "SELECT source, target, skill_pack, started_by, workflow_id, status FROM control.runs",
    ) == [
        (
            "azure-devops:contoso-source",
            "github:contoso-target",
            f"{PACK.ref}#{PACK.digest}",
            "user:starter-1",
            "contoso-poc.run_0007.discover",
            "completed",
        )
    ]


# The Org Supervisor's plan over the domain catalog (ADR-045). The run has no topology facts, so
# the agent sees the catalog's coverage alone.
async def test_domain_plan_is_stored_as_the_org_supervisors_output(pool: Pool) -> None:
    acts = activities(pool, model=WithTopology(Scripted()))
    plan = await ActivityEnvironment().run(acts.plan_domains, RUN)
    assert plan.source == "agent"
    # Every domain the pack has a skill for, in the catalog's order, with that domain's skills.
    assert [t.domain for t in plan.domains] == expected_domains()
    for task in plan.domains:
        assert task.order == DOMAINS.domains[task.domain].order
        assert set(task.skills) == {
            s.ref for s in SOURCE_SKILLS.values() if s.front_matter.domain == task.domain
        }
    assert plan.catalog_order == {t.domain: t.order for t in plan.domains}
    assert await rows(
        pool, "SELECT agent, output_key, source, reason FROM control.agent_outputs"
    ) == [(ORG_SUPERVISOR, "org", "agent", None)]


async def test_stored_domain_plan_is_returned_again(pool: Pool) -> None:
    stored = DomainPlan(
        source="agent", pack=PACK.ref, domains=(TASK.model_copy(update={"order": 2}),)
    )
    await PostgresRunStore(pool).save_output(
        TENANT, "run_0007", ORG_SUPERVISOR, "org", stored.model_dump(mode="json")
    )
    assert await ActivityEnvironment().run(activities(pool).plan_domains, RUN) == stored


# The plan is made once: the probe and the domain supervisor are not asked again (ADR-044).
async def test_extraction_plan_is_stored_per_domain_and_returned_again(pool: Pool) -> None:
    run = RUN.model_copy(update={"scopes": SCOPES[:1]})
    task = DiscoverDomainInput(run=run, pack=PACK.ref, task=TASK)
    ledger = InMemoryLedger()
    gw = discovery_gateway(ledger=ledger)
    model = WithTopology(Scripted())
    async with asgi_transport(gw) as transport:
        acts = activities(pool, transport, model)
        first = await ActivityEnvironment().run(acts.plan_domain, task)
        again = await ActivityEnvironment().run(acts.plan_domain, task)
    (planned,) = first.invocations
    assert (first.source, planned.mode, planned.mode_source) == ("agent", "deterministic", "agent")
    assert planned.volume is not None
    assert again == first
    probes = [row for row in ledger.rows() if row.entry.principal == MODE_PROBE]
    assert [row.entry.outcome for row in probes] == ["ok"]
    assert len(model.supervisor_calls) == 1
    assert await rows(pool, "SELECT agent, output_key FROM control.agent_outputs") == [
        (DOMAIN_SUPERVISOR, TASK.domain)
    ]


async def test_stored_extraction_plan_is_returned_again(pool: Pool) -> None:
    planned = default_extraction_plan(PACK, TASK, RUN)
    stored = planned.model_copy(update={"invocations": (), "source": "agent", "reason": None})
    await PostgresRunStore(pool).save_output(
        TENANT, "run_0007", DOMAIN_SUPERVISOR, TASK.domain, stored.model_dump(mode="json")
    )
    task = DiscoverDomainInput(run=RUN, pack=PACK.ref, task=TASK)
    assert await ActivityEnvironment().run(activities(pool).plan_domain, task) == stored


# An investigation is made once: a retried activity returns the saved finding and asks the
# model nothing again (ADR-050).
async def test_an_investigation_is_saved_and_returned_again(pool: Pool) -> None:
    env = ActivityEnvironment()
    env.info = replace(env.info, workflow_id="contoso-poc.run_0007.discover")
    policy = next(s for s in PACK.skills.values() if s.front_matter.entity == "code.repo-policy")
    record_id = "ent:contoso-poc:azure-devops:a:policy:7"
    unknown = Unknown(
        id=unknown_id(record_id, "status-producer"),
        skill=policy.ref,
        kind="status-producer",
        record_id=record_id,
        record={"id": record_id, "rule": {"kind": "external_status", "genre": "sonarcloud"}},
        question="Which service posts this status?",
    )
    task = InvestigateUnknown(tenant=TENANT, run_id="run_0007", pack=PACK.ref, unknown=unknown)
    model = WithTopology(Scripted())
    async with asgi_transport(discovery_gateway(PACK)) as transport:
        acts = activities(pool, transport, model)
        await env.run(acts.record_run, RUN)
        first = await env.run(acts.investigate_unknown, task)
        # Another worker, whose checkpointer never saw the first run.
        again = await env.run(activities(pool, transport, model).investigate_unknown, task)
    assert (first.source, first.finding.classification) == ("agent", "extension")
    assert again == first
    assert len(model.investigator_calls) == 2
    assert await rows(pool, "SELECT agent, output_key FROM control.agent_outputs") == [
        ("unknown_investigator", unknown.id)
    ]


# A proposal is made once: a retry on another worker returns the saved one and asks the model
# nothing again (ADR-052).
async def test_a_mapping_proposal_is_saved_and_returned_again(pool: Pool) -> None:
    env = ActivityEnvironment()
    env.info = replace(env.info, workflow_id="contoso-poc.run_0007.discover")
    push = next(s for s in PACK.skills.values() if s.front_matter.entity == "code.push-policy")
    scope = {"project": "a"}
    issue = MappingIssue(
        item_key="item_" + "a" * 24, kind="unmapped", source_signature="ado.policy.push",
        item={"type_id": "t"}, call=dict(scope),
        emitted={"scope": {"kind": "project", "project": "a"}, "enforcement": "blocking"},
    )  # fmt: skip
    ref = EntitySetRef(
        tenant=TENANT, run_id="run_0007", invocation_id=invocation_id(push.ref, scope),
        skill=push.ref, entity="push_policy", count=0, digest=entity_set_digest([]),
        source="extractor", unmapped=1,
    )  # fmt: skip
    model = WithTopology(Scripted())
    async with asgi_transport(discovery_gateway(PACK)) as transport:
        acts = activities(pool, transport, model)
        await env.run(acts.record_run, RUN)
        await PostgresEntityStore(pool).save_set(ref, scope, [], issues=[issue])
        (item,) = (await env.run(acts.find_unmapped, FindUnmapped(
            tenant=TENANT, run_id="run_0007", pack=PACK.ref))).items  # fmt: skip
        task = ProposeMapping(tenant=TENANT, run_id="run_0007", pack=PACK.ref, item=item)
        first = await env.run(acts.propose_mapping, task)
        again = await env.run(activities(pool, transport, model).propose_mapping, task)
    assert (first.source, first.proposal.lowering) == ("agent", "emulated")
    assert again == first
    assert len(model.mapping_calls) == 1
    assert await rows(pool, "SELECT status FROM control.mapping_queue") == [("proposed",)]


# search_existing_rule before the Mapping Agent (doc 10, 11.2; ADR-064), on the push-policy
# item the scripted agent proposes reserved-names path restrictions for.
PUSH_SIGNATURE = "ado.policy.push"
PUSH_EMITTED: dict[str, Any] = {
    "scope": {"kind": "project", "project": "a"},
    "enforcement": "blocking",
}


async def propose_push(
    pool: Pool, model: WithTopology, embed: Embedder | None = None
) -> ProposedMapping:
    env = ActivityEnvironment()
    env.info = replace(env.info, workflow_id="contoso-poc.run_0007.discover")
    push = next(s for s in PACK.skills.values() if s.front_matter.entity == "code.push-policy")
    scope = {"project": "a"}
    issue = MappingIssue(
        item_key="item_" + "a" * 24, kind="unmapped", source_signature=PUSH_SIGNATURE,
        item={"type_id": "t"}, call=dict(scope), emitted=PUSH_EMITTED,
    )  # fmt: skip
    ref = EntitySetRef(
        tenant=TENANT, run_id="run_0007", invocation_id=invocation_id(push.ref, scope),
        skill=push.ref, entity="push_policy", count=0, digest=entity_set_digest([]),
        source="extractor", unmapped=1,
    )  # fmt: skip
    async with asgi_transport(discovery_gateway(PACK)) as transport:
        acts = activities(pool, transport, model, embed)
        await env.run(acts.record_run, RUN)
        await PostgresEntityStore(pool).save_set(ref, scope, [], issues=[issue])
        (item,) = (await env.run(acts.find_unmapped, FindUnmapped(
            tenant=TENANT, run_id="run_0007", pack=PACK.ref))).items  # fmt: skip
        task = ProposeMapping(tenant=TENANT, run_id="run_0007", pack=PACK.ref, item=item)
        proposed: ProposedMapping = await env.run(acts.propose_mapping, task)
    return proposed


async def test_an_exact_rule_proposes_without_the_agent(pool: Pool) -> None:
    await approve_rule(pool, library_rule("rule:push.reserved", PUSH_SIGNATURE))
    model, embed = WithTopology(Scripted()), Embedder(unit(1.0))
    proposed = await propose_push(pool, model, embed)
    assert proposed.source == "rule"
    assert proposed.rule is not None
    assert proposed.rule.outcome == "found"
    assert (proposed.proposal.confidence, proposed.proposal.evidence) == (
        1.0,
        ("rule:push.reserved@1",),
    )
    assert (model.mapping_calls, embed.calls) == ([], [])
    # Validated and approved already: approving the item does not wait for the sandbox.
    assert DecidedMapping.of(proposed, "dec:mapping:x", approved=True).status == "approved"


async def test_a_similar_rule_is_a_candidate_for_a_sandbox_run(pool: Pool) -> None:
    await approve_rule(pool, library_rule("rule:push.similar", "ado.policy.reserved"), unit(1.0))
    model, embed = WithTopology(Scripted()), Embedder(unit(1.0, 0.3))
    proposed = await propose_push(pool, model, embed)
    assert proposed.source == "rule"
    assert proposed.rule is not None
    assert proposed.rule.outcome == "candidate"
    assert proposed.proposal.confidence == pytest.approx(1 / math.sqrt(1.09), abs=1e-4)
    assert model.mapping_calls == []
    (texts,) = embed.calls
    assert texts == ("entity: push_policy\nsignature: ado.policy.push\ntype_id: text",)
    assert DecidedMapping.of(proposed, "dec:mapping:x", approved=True).status == "pending_rule"


async def test_less_similar_rules_reach_the_agent_as_examples(pool: Pool) -> None:
    await approve_rule(pool, library_rule("rule:push.example", "ado.policy.reserved"), unit(1.0))
    model, embed = WithTopology(Scripted()), Embedder(unit(1.0, 0.8))
    proposed = await propose_push(pool, model, embed)
    assert proposed.source == "agent"
    assert proposed.rule is not None
    assert (proposed.rule.outcome, [str(h.rule) for h in proposed.rule.examples]) == (
        "miss",
        ["rule:push.example@1"],
    )
    (request,) = model.mapping_calls
    shown = quoted_block(request, EXAMPLES_ORIGIN)
    assert shown is not None
    assert "rule:push.example" in shown
    assert "rule-approver" not in shown


async def test_a_rule_whose_form_does_not_fit_is_set_aside_for_the_agent(pool: Pool) -> None:
    broken = {"proposed_ir": {"blocked_paths": "not a list"}, "github_lowering": None}
    await approve_rule(pool, library_rule("rule:push.broken", PUSH_SIGNATURE, broken))
    model = WithTopology(Scripted())
    proposed = await propose_push(pool, model)
    assert proposed.source == "agent"
    assert proposed.rule is not None
    assert proposed.rule.outcome == "found"
    assert proposed.rule.set_aside is not None
    (request,) = model.mapping_calls
    assert "rule:push.broken" in (quoted_block(request, EXAMPLES_ORIGIN) or "")


async def test_an_empty_library_costs_no_embed_call(pool: Pool) -> None:
    model, embed = WithTopology(Scripted()), Embedder(unit(1.0))
    proposed = await propose_push(pool, model, embed)
    assert proposed.source == "agent"
    assert proposed.rule is not None
    assert (proposed.rule.outcome, proposed.rule.examples) == ("miss", ())
    assert embed.calls == []


# Doc 10, 11.4 (ADR-066): approval, promotion and seeding on Postgres.
def rule_activities(pool: Pool) -> RuleActivities:
    return RuleActivities(activities(pool).deps)


async def validated(pool: Pool, rule: RuleVersion) -> None:
    store = PostgresRuleStore(pool)
    ref = RuleRef(rule_id=rule.rule_id, version=rule.version)
    await store.add(rule)
    await store.set_status(ref, "pending_approval")
    await store.record_validation(RuleValidation(
        rule_id=rule.rule_id, version=rule.version, sandbox_run_id="sbx_1", scenario="s",
        result="passed", at=AT,
    ))  # fmt: skip


async def test_approving_a_new_version_deprecates_the_older_one(pool: Pool) -> None:
    first = library_rule("rule:push.reserved", "ado.policy.reserved")
    await approve_rule(pool, first)
    second = first.model_copy(update={"version": 2})
    await validated(pool, second)
    acts = rule_activities(pool)
    ref = RuleRef(rule_id=second.rule_id, version=2)
    task = DecideRule(tenant=TENANT, run_id="run_0042", rule=ref, choice="approve",
                      by="user:rule-approver-2", at=AT)  # fmt: skip
    report = await ActivityEnvironment().run(acts.decide_rule, task)
    assert (report.status, str(report.replaced)) == ("approved", "rule:push.reserved@1")
    older = await PostgresRuleStore(pool).get(RuleRef(rule_id=first.rule_id, version=1))
    assert older is not None
    assert (older.status, older.deprecated_by) == ("deprecated", ref)
    again = await ActivityEnvironment().run(acts.decide_rule, task)
    assert again.status == "approved"


async def promotion(pool: Pool, rule: RuleVersion) -> PromotedRule:
    await approve_rule(pool, rule)
    acts = rule_activities(pool)
    task = PromoteRuleInput(
        tenant=TENANT, run_id="run_0043", rule=RuleRef(rule_id=rule.rule_id, version=1),
        pack=PACK.ref, workflow_id="w", started_by="user:ops-1", roles=RoleGrants(),
        timeouts=RUN.timeouts, reminder_seconds=60,
    )  # fmt: skip
    promoted: PromotedRule = await ActivityEnvironment().run(acts.promote_rule, task)
    return promoted


async def test_a_rule_holding_a_tenant_name_is_not_promoted(pool: Pool) -> None:
    lowering = {"ruleset_rule": "file_path_restriction", "level": "repository",
                "target": "contoso-source"}  # fmt: skip
    emit = {**RULE_EMIT, "github_lowering": lowering}
    promoted = await promotion(pool, library_rule("rule:push.named", "ado.policy.x", emit))
    assert promoted.rule is None
    assert promoted.refused is not None
    assert "holds 1 of this tenant's names" in promoted.refused
    assert "contoso-source" not in promoted.refused


async def test_a_clean_rule_is_promoted_as_a_global_version_waiting_for_validation(
    pool: Pool,
) -> None:
    promoted = await promotion(pool, library_rule("rule:push.clean", "ado.policy.clean"))
    assert str(promoted.rule) == "rule:push.clean@2"
    stored = await PostgresRuleStore(pool).get(RuleRef(rule_id="rule:push.clean", version=2))
    assert stored is not None
    assert (stored.rule.scope, stored.status) == ("global", "pending_validation")


async def test_seeding_stores_each_seed_once_waiting_for_validation(pool: Pool) -> None:
    acts = rule_activities(pool)
    task = SeedRulesInput(tenant=TENANT, run_id="run_0044", pack=PACK.ref, workflow_id="w",
                          started_by="user:ops-1", roles=RoleGrants(), timeouts=RUN.timeouts,
                          reminder_seconds=60)  # fmt: skip
    first = await ActivityEnvironment().run(acts.seed_rules, task)
    again = await ActivityEnvironment().run(acts.seed_rules, task)
    assert len(first.waiting) == len(load_seed_rules(PACK.root))
    assert {r.version for r in first.waiting} == {1}
    assert again.waiting == first.waiting
    stored = await PostgresRuleStore(pool).get(first.waiting[0])
    assert stored is not None
    assert (stored.rule.scope, stored.status, stored.rule.origin.agent) == (
        "global", "pending_validation", "rule_seed",
    )  # fmt: skip


# A rejected version, validated again as the next version once the pack changed (ADR-066).
async def revalidation(pool: Pool, ref: RuleRef) -> RevalidatedRule:
    task = RevalidateRuleInput(
        tenant=TENANT, run_id="run_0045", rule=ref, pack=PACK.ref, workflow_id="w",
        started_by="user:ops-1", roles=RoleGrants(), timeouts=RUN.timeouts, reminder_seconds=60,
    )  # fmt: skip
    again: RevalidatedRule = await ActivityEnvironment().run(
        rule_activities(pool).revalidate_rule, task
    )
    return again


async def test_a_version_its_cases_rejected_is_stored_again_under_a_changed_pack(
    pool: Pool,
) -> None:
    rule = library_rule("rule:push.again", "ado.policy.again")
    ref = await judged(pool, rule, ["failed", "passed"])
    again = await revalidation(pool, ref)
    assert (str(again.rule), again.refused) == ("rule:push.again@2", None)
    store = PostgresRuleStore(pool)
    second = await store.get(RuleRef(rule_id=rule.rule_id, version=2))
    assert second is not None
    assert (second.status, second.rule.emit) == ("pending_validation", rule.emit)
    first = await store.get(ref)
    assert first is not None
    assert first.status == "rejected"


async def test_a_rejection_under_the_same_pack_stands(pool: Pool) -> None:
    rule = library_rule("rule:push.same", "ado.policy.same")
    ref = await judged(pool, rule, ["failed"], pinned_pack(PACK.ref, PACK.digest))
    again = await revalidation(pool, ref)
    assert again.rule is None
    assert again.refused is not None
    assert "same pack" in again.refused


async def test_a_rule_approvers_rejection_stands(pool: Pool) -> None:
    ref = await judged(pool, library_rule("rule:push.human", "ado.policy.human"), ["passed"])
    again = await revalidation(pool, ref)
    assert again.refused is not None
    assert "a rule approver rejected" in again.refused


async def test_a_version_still_waiting_is_validated_not_revalidated(pool: Pool) -> None:
    ref = await judged(pool, library_rule("rule:push.wait", "ado.policy.wait"), ["not_run"])
    again = await revalidation(pool, ref)
    assert again.refused is not None
    assert "is pending_validation" in again.refused
    assert "validate-rule" in again.refused
    last = await PostgresRuleStore(pool).last_validation(ref)
    assert last is not None
    assert (last.pack, last.cases) == (OLD_PACK, (("s#0", "not_run"),))
