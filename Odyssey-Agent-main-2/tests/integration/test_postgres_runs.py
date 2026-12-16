from collections.abc import AsyncIterator, Iterator
from typing import Any
from uuid import UUID

import pytest
from postgres_helpers import scratch_database
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from urmp_contracts.checklist import ChecklistQuestion, asked_item, unreadable_item
from urmp_contracts.errors import ConfigError, RunConflictError, StoreUnavailableError
from urmp_contracts.identity_map import IdentityLink
from urmp_contracts.mapping_run import MappingContext
from urmp_contracts.org_dag import PlannedOp
from urmp_contracts.providers import Constraint, ProviderResolution
from urmp_contracts.reconcile import ReconcileAnswer, ReconcileItem
from urmp_contracts.runs import RunRecord
from urmp_contracts.target_snapshot import TargetFingerprint
from urmp_contracts.topology import ProjectRef, TopologyDecision, TopologyEvidence
from urmp_control.storage.migrations import apply_migrations
from urmp_control.storage.runs import PostgresRunStore

pytestmark = pytest.mark.integration

# Where a run and its agents' outputs live (doc 10, 5.4; ADR-038). A run is recorded once and
# pins its skill pack; an agent output is saved once, and a retry finds it again.
Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]
DIGEST = "sha256:" + "0" * 64
RECORD = RunRecord(
    tenant="contoso-poc",
    run_id="run_0007",
    source="azure-devops:contoso-source",
    target="github:contoso-target",
    skill_pack=f"urmp-skills@0.4.0#{DIGEST}",
    started_by="user:starter-1",
    workflow_id="contoso-poc.run_0007.discover",
)
PLAN: dict[str, Any] = {"source": "fallback", "reason": "not built", "domains": []}
PROVIDERS = ProviderResolution.model_validate(
    {
        "tenant": "contoso-poc",
        "run_id": "run_0007",
        "source": {
            "endpoint": "azure-devops:contoso-source",
            "flavor": "cloud",
            "deployment_type": "hosted",
            "scale_unit": "tfsprodcin2",
            "region": "Central India",
            "geography": "India",
            "tenant_id": None,
        },
        "target": {
            "endpoint": "github:contoso-target",
            "flavor": "ghec",
            "org_id": 1000001,
            "plan": "enterprise",
            "emu": False,
            "geography": "United States",
        },
        "constraints": [{"id": "residency-mismatch", "hard_stop": True, "message": "x"}],
    }
)

EVIDENCE = TopologyEvidence(
    tenant="contoso-poc", run_id="run_0007", projects=(), links=(), evidence=("ledger:1",)
)
TEST1 = ProjectRef(id=UUID("fd7d5726-42ad-55a0-9ca0-aee8f578d1bf"), name="test1")
DECISION = TopologyDecision(
    tenant="contoso-poc", run_id="run_0007", topology="A", excluded=(TEST1,)
)


@pytest.fixture
def database() -> Iterator[str]:
    with scratch_database() as conninfo:
        yield conninfo


@pytest.fixture
async def pool(database: str) -> AsyncIterator[Pool]:
    opened: Pool = AsyncConnectionPool(database, min_size=1, max_size=2, open=False)
    await opened.open()
    async with opened.connection() as conn:
        await apply_migrations(conn)
    try:
        yield opened
    finally:
        await opened.close()


async def rows(pool: Pool, sql: str) -> list[tuple[Any, ...]]:
    async with pool.connection() as conn:
        cursor = await conn.execute(sql.encode("utf-8"))
        return await cursor.fetchall()


async def test_started_run_is_discovering(pool: Pool) -> None:
    await PostgresRunStore(pool).start(RECORD)
    assert await rows(
        pool, "SELECT run_id, skill_pack, started_by, topology, status FROM control.runs"
    ) == [("run_0007", RECORD.skill_pack, "user:starter-1", None, "discovering")]


async def test_starting_the_same_run_again_sets_it_discovering(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.start(RECORD)
    await store.set_status("contoso-poc", "run_0007", "completed")
    await store.start(RECORD)
    assert await rows(pool, "SELECT status FROM control.runs") == [("discovering",)]


async def test_run_restarted_on_another_pack_is_a_conflict(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.start(RECORD)
    other = RECORD.model_copy(update={"skill_pack": f"urmp-skills@0.5.0#{DIGEST}"})
    with pytest.raises(RunConflictError, match="skill_pack"):
        await store.start(other)
    assert await rows(pool, "SELECT skill_pack FROM control.runs") == [(RECORD.skill_pack,)]


async def test_status_moves_on(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.start(RECORD)
    await store.set_status("contoso-poc", "run_0007", "awaiting_decisions")
    assert await rows(pool, "SELECT status FROM control.runs") == [("awaiting_decisions",)]


async def test_status_of_a_run_never_recorded_is_refused(pool: Pool) -> None:
    with pytest.raises(ConfigError, match="run_0008"):
        await PostgresRunStore(pool).set_status("contoso-poc", "run_0008", "completed")


async def test_saved_output_is_found_again(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    assert await store.find_output("contoso-poc", "run_0007", "org_supervisor", "org") is None
    await store.save_output("contoso-poc", "run_0007", "org_supervisor", "org", PLAN)
    assert await store.find_output("contoso-poc", "run_0007", "org_supervisor", "org") == PLAN
    assert await rows(
        pool, "SELECT agent, output_key, source, reason FROM control.agent_outputs"
    ) == [("org_supervisor", "org", "fallback", "not built")]


async def test_saving_the_same_output_again_writes_nothing(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.save_output("contoso-poc", "run_0007", "org_supervisor", "org", PLAN)
    await store.save_output("contoso-poc", "run_0007", "org_supervisor", "org", dict(PLAN))
    assert await rows(pool, "SELECT count(*) FROM control.agent_outputs") == [(1,)]


async def test_another_output_under_a_saved_key_is_a_conflict(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.save_output("contoso-poc", "run_0007", "domain_supervisor", "code", PLAN)
    other = {**PLAN, "source": "agent", "reason": None}
    with pytest.raises(RunConflictError, match="domain_supervisor code"):
        await store.save_output("contoso-poc", "run_0007", "domain_supervisor", "code", other)


# Doc 10, 6.1: the resolution is kept with the run, and a retry or a restart of the run gets the
# stored one back rather than resolving again.
async def test_saved_providers_are_found_again(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.start(RECORD)
    assert await store.find_providers("contoso-poc", "run_0007") is None
    await store.save_providers(PROVIDERS)
    assert await store.find_providers("contoso-poc", "run_0007") == PROVIDERS


async def test_saving_the_same_providers_again_writes_nothing(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.start(RECORD)
    await store.save_providers(PROVIDERS)
    await store.save_providers(PROVIDERS)
    assert await store.find_providers("contoso-poc", "run_0007") == PROVIDERS


async def test_other_providers_for_a_resolved_run_are_a_conflict(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.start(RECORD)
    await store.save_providers(PROVIDERS)
    other = PROVIDERS.model_copy(
        update={"constraints": (Constraint(id="x", hard_stop=True, message="y"),)}
    )
    with pytest.raises(RunConflictError, match="providers"):
        await store.save_providers(other)
    assert await store.find_providers("contoso-poc", "run_0007") == PROVIDERS


async def test_providers_of_a_run_never_recorded_are_refused(pool: Pool) -> None:
    with pytest.raises(ConfigError, match="never recorded"):
        await PostgresRunStore(pool).save_providers(PROVIDERS)


# Doc 10, 6.2: the evidence is saved before the Topology Agent reads it, so a retry hands the
# agent the same task; the decision is saved once, with the topology column.
async def test_saved_topology_evidence_is_found_again(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.start(RECORD)
    assert await store.find_topology_evidence("contoso-poc", "run_0007") is None
    await store.save_topology_evidence(EVIDENCE)
    await store.save_topology_evidence(EVIDENCE)
    assert await store.find_topology_evidence("contoso-poc", "run_0007") == EVIDENCE


async def test_other_evidence_for_a_run_is_a_conflict(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.start(RECORD)
    await store.save_topology_evidence(EVIDENCE)
    with pytest.raises(RunConflictError, match="topology_evidence"):
        await store.save_topology_evidence(EVIDENCE.model_copy(update={"evidence": ("ledger:2",)}))


async def test_the_decision_sets_the_topology_once(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.start(RECORD)
    assert await store.find_topology_decision("contoso-poc", "run_0007") is None
    await store.save_topology_decision(DECISION)
    await store.save_topology_decision(DECISION)
    assert await store.find_topology_decision("contoso-poc", "run_0007") == DECISION
    assert await rows(pool, "SELECT topology FROM control.runs") == [("A",)]
    with pytest.raises(RunConflictError, match="topology_decision"):
        await store.save_topology_decision(DECISION.model_copy(update={"topology": "B"}))
    assert await rows(pool, "SELECT topology FROM control.runs") == [("A",)]


async def test_a_topology_without_its_decision_is_refused_by_the_table(pool: Pool) -> None:
    await PostgresRunStore(pool).start(RECORD)
    async with pool.connection() as conn:
        with pytest.raises(Exception, match="runs_topology_decided"):
            await conn.execute("UPDATE control.runs SET topology = 'A'")


async def test_topology_of_a_run_never_recorded_is_refused(pool: Pool) -> None:
    with pytest.raises(ConfigError, match="never recorded"):
        await PostgresRunStore(pool).save_topology_decision(DECISION)


# Each project's reads are kept as they are made, so a retried gather goes on from the next
# project (ADR-041); the first record saved for a project is the one kept.
READS: dict[str, Any] = {"project": {"id": str(TEST1.id), "name": "test1"}, "submodules": []}


async def test_saved_project_reads_are_found_again(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.start(RECORD)
    assert await store.find_topology_reads("contoso-poc", "run_0007") == {}
    await store.save_topology_reads("contoso-poc", "run_0007", TEST1.id, READS)
    assert await store.find_topology_reads("contoso-poc", "run_0007") == {TEST1.id: READS}
    assert await store.find_topology_reads("contoso-poc", "run_0008") == {}


async def test_the_first_reads_saved_for_a_project_are_kept(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.start(RECORD)
    await store.save_topology_reads("contoso-poc", "run_0007", TEST1.id, READS)
    await store.save_topology_reads("contoso-poc", "run_0007", TEST1.id, {**READS, "x": 1})
    assert await store.find_topology_reads("contoso-poc", "run_0007") == {TEST1.id: READS}


async def test_reads_of_a_run_never_recorded_are_refused(pool: Pool) -> None:
    with pytest.raises(ConfigError, match="never recorded"):
        await PostgresRunStore(pool).save_topology_reads("contoso-poc", "run_0008", TEST1.id, READS)


ASKED = asked_item(
    "azure-devops/governance.org-policies@0.1.0",
    ChecklistQuestion(
        key="public-projects", when="always", question="Public projects?", choices=("on", "off"),
        blocking=False,
    ),
)  # fmt: skip
REFUSED = unreadable_item(
    "azure-devops/integrations.pat@0.1.0", "inv_0123456789abcdef01234567", "refused (403)", None
)


# Checklist items a run raised (doc 10, 7.4; ADR-049).
async def test_raised_checklist_items_are_found_again_in_order(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.start(RECORD)
    await store.save_checklist("contoso-poc", "run_0007", (REFUSED,))
    await store.save_checklist("contoso-poc", "run_0007", (ASKED,))
    assert await store.find_checklist("contoso-poc", "run_0007") == (REFUSED, ASKED)
    assert await store.find_checklist("contoso-poc", "run_0008") == ()


async def test_raising_an_item_again_keeps_the_first(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.start(RECORD)
    await store.save_checklist("contoso-poc", "run_0007", (ASKED,))
    again = ASKED.model_copy(update={"question": "Other?"})
    await store.save_checklist("contoso-poc", "run_0007", (again, REFUSED))
    assert await store.find_checklist("contoso-poc", "run_0007") == (ASKED, REFUSED)


async def test_items_of_a_run_never_recorded_are_refused(pool: Pool) -> None:
    with pytest.raises(ConfigError, match="never recorded"):
        await PostgresRunStore(pool).save_checklist("contoso-poc", "run_0008", (ASKED,))


# Doc 10, 8.1 (ADR-051).
async def test_the_mapping_context_is_saved_once(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.start(RECORD)
    context = MappingContext.of(
        "contoso-poc", "run_0007", PROVIDERS.target, DECISION, {"dec:a": "x"}
    )
    assert await store.find_mapping_context("contoso-poc", "run_0007") is None
    await store.save_mapping_context(context)
    await store.save_mapping_context(context)
    assert await store.find_mapping_context("contoso-poc", "run_0007") == context
    other = context.model_copy(update={"decisions": {"dec:a": "y"}})
    with pytest.raises(RunConflictError):
        await store.save_mapping_context(other)


# Doc 10, 8.3 (ADR-053): settled links are kept per tenant and the latest wins.
def link(name: str, **fields: Any) -> IdentityLink:
    base: dict[str, Any] = {
        "identity_id": f"ent:contoso-poc:azure-devops:aad:identity:{name}", "kind": "member",
        "decision": "auto", "method": "attested", "confidence": 0.99,
        "target": {"github_login": f"{name}-gh"},
    }  # fmt: skip
    return IdentityLink.model_validate({**base, **fields})


async def test_settled_identity_links_are_kept_and_the_latest_wins(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    waiting = link("guest", kind="guest", decision="needs_human_decision", method="guest",
                   target={"outside_collaborator": True})  # fmt: skip
    invited = link("lead", decision="pending_invite", method="invite", target={"invite": "email"})
    await store.save_identity_links("contoso-poc", "run_0007", [link("a"), waiting, invited])
    assert list(await store.find_identity_links("contoso-poc")) == [link("a").identity_id]
    changed = link("a", target={"github_login": "other-gh"})
    await store.save_identity_links("contoso-poc", "run_0008", [changed])
    assert await store.find_identity_links("contoso-poc") == {changed.identity_id: changed}
    assert await store.find_identity_links("other-tenant") == {}


def fingerprint(entity: str, key: str, line: int) -> TargetFingerprint:
    return TargetFingerprint(entity=entity, key=key, fingerprint="sha256:" + "a" * 64, line=line)


# A run's target fingerprints (ADR-055): one per snapshot object; saving again replaces them all.
async def test_target_fingerprints_are_replaced_and_found_by_entity(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    first = [fingerprint("code.repo", '["a"]', 0), fingerprint("identity.team", '["p"]', 1)]
    await store.save_target_fingerprints("contoso-poc", "run_0007", first)
    again = [fingerprint("code.repo", '["b"]', 0)]
    await store.save_target_fingerprints("contoso-poc", "run_0007", again)
    assert await store.find_target_fingerprints("contoso-poc", "run_0007") == again
    assert await store.find_target_fingerprints("contoso-poc", "run_0007", "identity.team") == []
    assert await store.find_target_fingerprints("contoso-poc", "run_0008") == []


def reconciled(label: str, classification: str = "absent") -> ReconcileItem:
    asks = {"options": ("rename_ours", "skip"), "default": "rename_ours", "action": "decide"}
    return ReconcileItem.model_validate({
        "entity": "code.repo", "key": f'["{label}"]', "label": f"code.repo:{label}",
        "classification": classification,
        **(asks if classification == "conflict" else {"action": "create"}),
    })  # fmt: skip


# A run's reconcile items (ADR-056): saved whole, then each asked one gets its answer.
async def test_reconcile_items_are_replaced_and_answered(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.save_reconcile_items("contoso-poc", "run_0007", [reconciled("a")])
    items = [reconciled("b"), reconciled("lib", "conflict")]
    await store.save_reconcile_items("contoso-poc", "run_0007", items)
    answer = ReconcileAnswer(entity="code.repo", key='["lib"]', choice="skip", by="user:a-1")
    await store.answer_reconcile_items("contoso-poc", "run_0007", [answer])
    found = await store.find_reconcile_items("contoso-poc", "run_0007")
    assert [i.label for i in found] == ["code.repo:b", "code.repo:lib"]
    assert (found[1].choice, found[1].by) == ("skip", "user:a-1")


def planned(order: int, target: str) -> PlannedOp:
    return PlannedOp(operation_id=f"op:run_0007:{order:016x}", kind="create",
                     entity="code.repo", target=target, level=3, order=order,
                     item={"name": target})  # fmt: skip


# A run's org DAG (ADR-057): saved whole, read back in plan order.
async def test_plan_operations_are_replaced_and_read_in_order(pool: Pool) -> None:
    store = PostgresRunStore(pool)
    await store.save_plan_operations("contoso-poc", "run_0007", [planned(0, "old")])
    await store.save_plan_operations("contoso-poc", "run_0007", [planned(1, "b"), planned(0, "a")])
    found = await store.find_plan_operations("contoso-poc", "run_0007")
    assert [(o.order, o.target) for o in found] == [(0, "a"), (1, "b")]


async def test_unreachable_database_is_a_retryable_store_error(database: str) -> None:
    unreachable = make_conninfo(database, port="1", connect_timeout="1")
    closed: Pool = AsyncConnectionPool(unreachable, min_size=0, max_size=1, timeout=1, open=False)
    await closed.open()
    try:
        with pytest.raises(StoreUnavailableError) as caught:
            await PostgresRunStore(closed).start(RECORD)
        assert caught.value.retryable
        with pytest.raises(StoreUnavailableError):
            await PostgresRunStore(closed).find_output("contoso-poc", "run_0007", "a", "b")
    finally:
        await closed.close()
