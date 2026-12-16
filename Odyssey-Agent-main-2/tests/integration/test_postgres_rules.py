import math
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from postgres_helpers import scratch_database
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from psycopg.errors import RaiseException
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from urmp_contracts.errors import ConfigError, RunConflictError, StoreUnavailableError
from urmp_contracts.rules import (
    EMBED_DIMENSIONS,
    RuleEmbedding,
    RuleRef,
    RuleValidation,
    RuleVersion,
)
from urmp_control.storage.migrations import apply_migrations
from urmp_control.storage.rules import PostgresRuleStore

pytestmark = pytest.mark.integration

# The rule library (doc 10, 11.1; ADR-063). These tests go around the store as well as through
# it: the database itself refuses edits, deletes, skipped statuses and unvalidated approvals.
Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]
AT = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
PAIR = "azure-devops->github"
SIGNATURE = "ado.policy:min-reviewers"
TENANT = "contoso-poc"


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


@pytest.fixture
def store(pool: Pool) -> PostgresRuleStore:
    return PostgresRuleStore(pool)


def rule(version: int = 1, **changes: Any) -> RuleVersion:
    raw: dict[str, Any] = {
        "rule_id": "rule:ado.policy.min-reviewers",
        "version": version,
        "kind": "mapping",
        "source_signature": SIGNATURE,
        "provider_pair": PAIR,
        "scope": f"tenant:{TENANT}",
        "emit": {"required_approving_review_count": "{count}"},
        "lowering": "native",
        "origin": {
            "agent": "mapping_agent",
            "run_id": "run_0007",
            "model": "fast",
            "prompt_version": "mapping_agent@3",
        },
        "evidence": "branch policy requiring a minimum number of reviewers",
    }
    raw.update(changes)
    return RuleVersion.model_validate(raw)


def ref(r: RuleVersion) -> RuleRef:
    return RuleRef(rule_id=r.rule_id, version=r.version)


def passed(r: RuleVersion, scenario: str = "min-reviewers-2") -> RuleValidation:
    return RuleValidation(
        rule_id=r.rule_id, version=r.version, sandbox_run_id="sbx_1", scenario=scenario,
        result="passed", at=AT,
    )  # fmt: skip


async def approved(store: PostgresRuleStore, r: RuleVersion) -> None:
    await store.add(r)
    await store.set_status(ref(r), "pending_approval")
    await store.record_validation(passed(r))
    await store.set_status(ref(r), "approved", approved_by="user:approver", at=AT)


def unit(*weights: float) -> tuple[float, ...]:
    padded = [*weights, *([0.0] * (EMBED_DIMENSIONS - len(weights)))]
    norm = math.sqrt(sum(w * w for w in padded))
    return tuple(w / norm for w in padded)


def embedding(r: RuleVersion, vector: tuple[float, ...]) -> RuleEmbedding:
    return RuleEmbedding(
        rule_id=r.rule_id, version=r.version, model="embed-model", vector=vector,
        text_sha256="sha256:" + "a" * 64,
    )  # fmt: skip


async def execute(pool: Pool, sql: str, *values: object) -> None:
    async with pool.connection() as conn:
        await conn.execute(sql, values)


class TestStore:
    async def test_added_rule_waits_for_validation(self, store: PostgresRuleStore) -> None:
        await store.add(rule())
        stored = await store.get(ref(rule()))
        assert stored is not None
        assert (stored.rule, stored.status, stored.passed_validations) == (
            rule(),
            "pending_validation",
            0,
        )

    async def test_adding_the_same_version_again_is_a_no_op(self, store: PostgresRuleStore) -> None:
        await store.add(rule())
        await store.add(rule())

    async def test_other_content_under_a_stored_version_is_a_conflict(
        self, store: PostgresRuleStore
    ) -> None:
        await store.add(rule())
        with pytest.raises(RunConflictError):
            await store.add(rule(evidence="something else"))

    async def test_approval_records_who_and_when(self, store: PostgresRuleStore) -> None:
        await approved(store, rule())
        stored = await store.get(ref(rule()))
        assert stored is not None
        assert (stored.status, stored.approved_by, stored.approved_at) == (
            "approved",
            "user:approver",
            AT,
        )
        assert stored.passed_validations == 1

    async def test_approval_without_a_passed_validation_is_refused(
        self, store: PostgresRuleStore
    ) -> None:
        await store.add(rule())
        await store.set_status(ref(rule()), "pending_approval")
        await store.record_validation(passed(rule()).model_copy(update={"result": "failed"}))
        with pytest.raises(ConfigError, match="has no passed validation"):
            await store.set_status(ref(rule()), "approved", approved_by="user:a", at=AT)

    async def test_status_cannot_skip_validation(self, store: PostgresRuleStore) -> None:
        await store.add(rule())
        await store.record_validation(passed(rule()))
        with pytest.raises(ConfigError, match="cannot go from pending_validation to approved"):
            await store.set_status(ref(rule()), "approved", approved_by="user:a", at=AT)

    async def test_rejected_rule_stays_rejected(self, store: PostgresRuleStore) -> None:
        await store.add(rule())
        await store.set_status(ref(rule()), "rejected")
        with pytest.raises(ConfigError, match="cannot go from rejected"):
            await store.set_status(ref(rule()), "pending_approval")

    async def test_approval_needs_an_approver(self, store: PostgresRuleStore) -> None:
        await store.add(rule())
        with pytest.raises(ConfigError, match="names who approved"):
            await store.set_status(ref(rule()), "approved")

    async def test_unknown_rule_status_change_is_refused(self, store: PostgresRuleStore) -> None:
        with pytest.raises(ConfigError, match="is not stored"):
            await store.set_status(ref(rule()), "rejected")

    async def test_deprecation_names_the_successor(self, store: PostgresRuleStore) -> None:
        await approved(store, rule(1))
        await approved(store, rule(2))
        await store.deprecate(ref(rule(1)), ref(rule(2)))
        stored = await store.get(ref(rule(1)))
        assert stored is not None
        assert (stored.status, stored.deprecated_by) == ("deprecated", ref(rule(2)))

    async def test_deprecating_toward_a_missing_version_is_refused(
        self, store: PostgresRuleStore
    ) -> None:
        await approved(store, rule(1))
        with pytest.raises(ConfigError, match="does not exist"):
            await store.deprecate(ref(rule(1)), ref(rule(9)))

    async def test_validation_of_a_missing_version_is_refused(
        self, store: PostgresRuleStore
    ) -> None:
        with pytest.raises(ConfigError, match="does not exist"):
            await store.record_validation(passed(rule()))


class TestDatabaseGuards:
    async def test_stored_content_cannot_be_edited(self, pool: Pool) -> None:
        await PostgresRuleStore(pool).add(rule())
        with pytest.raises(RaiseException, match="is immutable"):
            await execute(pool, "UPDATE control.rules SET evidence = 'changed'")

    async def test_rule_versions_cannot_be_deleted(self, pool: Pool) -> None:
        await PostgresRuleStore(pool).add(rule())
        with pytest.raises(RaiseException, match="never deleted"):
            await execute(pool, "DELETE FROM control.rules")

    async def test_validations_are_append_only(self, pool: Pool) -> None:
        store = PostgresRuleStore(pool)
        await store.add(rule())
        await store.record_validation(passed(rule()))
        with pytest.raises(RaiseException, match="append-only"):
            await execute(pool, "UPDATE control.rule_validations SET result = 'failed'")
        with pytest.raises(RaiseException, match="append-only"):
            await execute(pool, "DELETE FROM control.rule_validations")

    async def test_approval_without_validation_is_refused_in_sql(self, pool: Pool) -> None:
        store = PostgresRuleStore(pool)
        await store.add(rule())
        await store.set_status(ref(rule()), "pending_approval")
        with pytest.raises(RaiseException, match="has no passed validation"):
            await execute(
                pool,
                "UPDATE control.rules SET status = 'approved', approved_by = 'user:a',"
                " approved_at = now()",
            )


class TestSearch:
    async def test_signature_finds_approved_rules_tenant_first(
        self, store: PostgresRuleStore
    ) -> None:
        mine = rule()
        shared = rule(rule_id="rule:global.min-reviewers", scope="global")
        other = rule(rule_id="rule:other.min-reviewers", scope="tenant:fabrikam")
        waiting = rule(rule_id="rule:waiting.min-reviewers")
        for r in (shared, mine, other):
            await approved(store, r)
        await store.add(waiting)
        found = await store.find_by_signature(SIGNATURE, PAIR, TENANT, "mapping")
        assert [s.rule.rule_id for s in found] == [mine.rule_id, shared.rule_id]

    async def test_signature_lists_newer_versions_first(self, store: PostgresRuleStore) -> None:
        await approved(store, rule(1))
        await approved(store, rule(2))
        found = await store.find_by_signature(SIGNATURE, PAIR, TENANT, "mapping")
        assert [s.rule.version for s in found] == [2, 1]

    async def test_nearest_ranks_by_cosine_over_approved_rules_in_scope(
        self, store: PostgresRuleStore
    ) -> None:
        close = rule(rule_id="rule:close")
        far = rule(rule_id="rule:far", scope="global")
        hidden = rule(rule_id="rule:hidden", scope="tenant:fabrikam")
        waiting = rule(rule_id="rule:waiting")
        for r in (close, far, hidden):
            await approved(store, r)
        await store.add(waiting)
        await store.save_embedding(embedding(close, unit(1.0, 0.1)))
        await store.save_embedding(embedding(far, unit(0.2, 1.0)))
        await store.save_embedding(embedding(hidden, unit(1.0, 0.0)))
        await store.save_embedding(embedding(waiting, unit(1.0, 0.0)))
        found = await store.nearest(
            unit(1.0, 0.0), model="embed-model", provider_pair=PAIR, tenant=TENANT, kind="mapping"
        )
        assert [n.rule.rule.rule_id for n in found] == ["rule:close", "rule:far"]
        assert found[0].similarity == pytest.approx(1 / math.sqrt(1.01), abs=1e-5)

    async def test_nearest_only_compares_vectors_of_the_same_model(
        self, store: PostgresRuleStore
    ) -> None:
        await approved(store, rule())
        await store.save_embedding(embedding(rule(), unit(1.0)))
        found = await store.nearest(
            unit(1.0), model="another-model", provider_pair=PAIR, tenant=TENANT, kind="mapping"
        )
        assert found == []

    async def test_re_embedding_replaces_the_vector(self, store: PostgresRuleStore) -> None:
        await approved(store, rule())
        await store.save_embedding(embedding(rule(), unit(1.0)))
        await store.save_embedding(embedding(rule(), unit(0.0, 1.0)))
        (found,) = await store.nearest(
            unit(0.0, 1.0), model="embed-model", provider_pair=PAIR, tenant=TENANT, kind="mapping"
        )
        assert found.similarity == pytest.approx(1.0, abs=1e-5)

    async def test_query_of_the_wrong_size_is_refused(self, store: PostgresRuleStore) -> None:
        with pytest.raises(ConfigError, match="1024 values"):
            await store.nearest(
                (1.0,), model="embed-model", provider_pair=PAIR, tenant=TENANT, kind="mapping"
            )


# HNSW hands back its ef_search (40) nearest candidates before the scope filter; without
# pgvector's iterative scan a tenant's rule behind more than that many closer hidden ones is lost.
# A small table is sorted rather than indexed, so the test steers the planner onto the index.
INDEX_ONLY = "-c enable_seqscan=off -c enable_bitmapscan=off -c enable_sort=off"


async def test_index_search_finds_a_rule_behind_many_closer_hidden_ones(
    pool: Pool, database: str
) -> None:
    store = PostgresRuleStore(pool)
    for n in range(50):
        hidden = rule(rule_id=f"rule:hidden.{n}", scope="tenant:fabrikam")
        await approved(store, hidden)
        await store.save_embedding(embedding(hidden, unit(1.0, 0.001 * n)))
    await approved(store, rule())
    await store.save_embedding(embedding(rule(), unit(1.0, 1.0)))
    indexed: Pool = AsyncConnectionPool(
        make_conninfo(database, options=INDEX_ONLY), min_size=1, open=False
    )
    await indexed.open()
    try:
        found = await PostgresRuleStore(indexed).nearest(
            unit(1.0), model="embed-model", provider_pair=PAIR, tenant=TENANT, kind="mapping"
        )
    finally:
        await indexed.close()
    assert [n.rule.rule.rule_id for n in found] == [rule().rule_id]


async def test_unreachable_database_is_a_retryable_store_error(database: str) -> None:
    unreachable = make_conninfo(database, port="1", connect_timeout="1")
    closed: Pool = AsyncConnectionPool(unreachable, min_size=0, max_size=1, timeout=1, open=False)
    await closed.open()
    try:
        with pytest.raises(StoreUnavailableError) as caught:
            await PostgresRuleStore(closed).get(ref(rule()))
        assert caught.value.retryable
    finally:
        await closed.close()
