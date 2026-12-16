from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from postgres_helpers import scratch_database
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from urmp_contracts.discovery import (
    EntitySetRef,
    entity_set_digest,
    invocation_id,
    record_hash,
)
from urmp_contracts.errors import ConfigError, EntityConflictError, StoreUnavailableError
from urmp_contracts.mapping_run import MappingIssue, unmapped_id
from urmp_control.storage.entities import PostgresEntityStore
from urmp_control.storage.migrations import apply_migrations

pytestmark = pytest.mark.integration

# Extracted records of a run (doc 10, 5.4: state['inventory'] lives in control.entities with
# status extracted). Saving is idempotent, so an activity retried after its records were saved
# writes nothing twice (ADR-035).
Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]
SKILL = "azure-devops/code.repo@0.2.0"
ALPHA = {"project": "alpha"}
BETA = {"project": "beta"}


def record(name: str, **extra: Any) -> dict[str, Any]:
    return {"id": f"ent:contoso-poc:azure-devops:p1:repository:{name}", "name": name, **extra}


def set_ref(
    records: list[dict[str, Any]], scope: dict[str, str] = ALPHA, **changes: Any
) -> EntitySetRef:
    base: dict[str, Any] = {
        "tenant": "contoso-poc",
        "run_id": "run_0007",
        "invocation_id": invocation_id(SKILL, scope),
        "skill": SKILL,
        "entity": "repository",
        "count": len(records),
        "digest": entity_set_digest(record_hash(r) for r in records),
        "source": "extractor",
    }
    return EntitySetRef.model_validate({**base, **changes})


@pytest.fixture
def database() -> Iterator[str]:
    with scratch_database() as conninfo:
        yield conninfo


@pytest.fixture
async def pool(database: str) -> AsyncIterator[Pool]:
    opened: Pool = AsyncConnectionPool(database, min_size=1, max_size=4, open=False)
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


async def test_saved_set_is_found_again_with_its_records(pool: Pool) -> None:
    store = PostgresEntityStore(pool)
    records = [record("api"), record("web")]
    ref = set_ref(records)
    assert await store.find_set(ref.tenant, ref.run_id, ref.invocation_id) is None
    await store.save_set(ref, ALPHA, records)
    assert await store.find_set(ref.tenant, ref.run_id, ref.invocation_id) == ref
    stored = await rows(
        pool,
        "SELECT entity_id, entity, status, record, record_sha256, invocation_id"
        " FROM control.entities ORDER BY entity_id",
    )
    assert stored == [
        (r["id"], "repository", "extracted", r, record_hash(r), ref.invocation_id) for r in records
    ]
    (scope,) = await rows(pool, "SELECT scope FROM control.entity_sets")
    assert scope == (ALPHA,)


async def test_agent_set_keeps_its_prompt_model_and_fallback_reason(pool: Pool) -> None:
    store = PostgresEntityStore(pool)
    records = [record("api")]
    ref = set_ref(
        records,
        source="fallback",
        fallback_reason="LLM_BLOCKED: no",
        prompt_version="entity_agent@1",
        model_alias="fast",
    )
    await store.save_set(ref, ALPHA, records)
    assert await store.find_set(ref.tenant, ref.run_id, ref.invocation_id) == ref


# What later steps read back, such as the Unknown Investigator's search (ADR-050).
async def test_a_skills_records_are_found_in_id_order_across_scopes(pool: Pool) -> None:
    store = PostgresEntityStore(pool)
    await store.save_set(set_ref([record("web")]), ALPHA, [record("web")])
    await store.save_set(set_ref([record("api")], BETA), BETA, [record("api")])
    other = "azure-devops/code.ref@0.1.0"
    await store.save_set(
        set_ref([record("ref")], invocation_id=invocation_id(other, ALPHA), skill=other),
        ALPHA,
        [record("ref")],
    )
    assert await store.find_records("contoso-poc", "run_0007", SKILL) == [
        record("api"),
        record("web"),
    ]
    assert await store.find_records("contoso-poc", "run_0008", SKILL) == []


# Doc 10, 8.1 (ADR-051): rules kept per record, issues queued with their source item.
async def test_rules_and_issues_are_stored_with_the_set(pool: Pool) -> None:
    store = PostgresEntityStore(pool)
    records = [record("api")]
    issues = [
        MappingIssue(item_key="item_" + "a" * 24, kind="unmapped", source_signature="s-1",
                     item={"name": "x"}),
        MappingIssue(item_key="item_" + "b" * 24, kind="mapping_failed", source_signature="s-2",
                     detail="rule#a: size_bytes", item={"name": "y"}),
    ]  # fmt: skip
    ref = set_ref(records, unmapped=1, mapping_failed=1)
    rules = {records[0]["id"]: ("repo#a@0.1.0", "repo#b@0.1.0")}
    await store.save_set(ref, ALPHA, records, rules=rules, issues=issues)
    assert await store.find_set(ref.tenant, ref.run_id, ref.invocation_id) == ref
    assert await rows(pool, "SELECT rules_applied FROM control.entities") == [
        (["repo#a@0.1.0", "repo#b@0.1.0"],)
    ]
    assert await rows(
        pool,
        "SELECT item_key, kind, source_signature, detail, item, status FROM control.mapping_queue"
        " ORDER BY item_key",
    ) == [
        ("item_" + "a" * 24, "unmapped", "s-1", None, {"name": "x"}, "queued"),
        ("item_" + "b" * 24, "mapping_failed", "s-2", "rule#a: size_bytes", {"name": "y"},
         "queued"),
    ]  # fmt: skip


# Doc 10, 8.2 (ADR-052): the Mapping Agent's input is every queued unmapped item.
async def test_queued_unmapped_items_are_found_with_their_skill_until_proposed(pool: Pool) -> None:
    store = PostgresEntityStore(pool)
    records = [record("api")]
    unmapped = MappingIssue(item_key="item_" + "a" * 24, kind="unmapped", source_signature="s-1",
                            item={"name": "x"}, call={"project": "alpha"},
                            emitted={"scope": "p"}, record_id=records[0]["id"])  # fmt: skip
    failed = MappingIssue(item_key="item_" + "b" * 24, kind="mapping_failed",
                          source_signature="s-2", item={})  # fmt: skip
    ref = set_ref(records, unmapped=1, mapping_failed=1)
    await store.save_set(ref, ALPHA, records, issues=[unmapped, failed])
    (found,) = await store.find_unmapped("contoso-poc", "run_0007")
    assert (found.invocation_id, found.skill, found.entity, found.issue) == (
        ref.invocation_id, SKILL, "repository", unmapped,
    )  # fmt: skip
    assert found.id == unmapped_id(ref.invocation_id, unmapped.item_key)
    await store.mark_proposed("contoso-poc", "run_0007", found.ref())
    await store.mark_proposed("contoso-poc", "run_0007", found.ref())
    assert await store.find_unmapped("contoso-poc", "run_0007") == []
    # A proposed item is still found by its reference, for a retried proposal.
    assert await store.find_item("contoso-poc", "run_0007", found.ref()) == found
    assert await rows(pool, "SELECT status FROM control.mapping_queue ORDER BY item_key") == [
        ("proposed",), ("queued",),
    ]  # fmt: skip


async def test_issue_counts_must_match_the_issues(pool: Pool) -> None:
    records = [record("api")]
    issue = MappingIssue(item_key="item_" + "a" * 24, kind="unmapped", source_signature="s",
                         item={})  # fmt: skip
    with pytest.raises(ConfigError, match="unmapped"):
        await PostgresEntityStore(pool).save_set(set_ref(records), ALPHA, records, issues=[issue])


async def test_records_of_one_type_are_found_across_skills(pool: Pool) -> None:
    store = PostgresEntityStore(pool)
    await store.save_set(set_ref([record("web")]), ALPHA, [record("web")])
    assert await store.find_entity_records("contoso-poc", "run_0007", "repository") == [
        record("web")
    ]
    assert await store.find_entity_records("contoso-poc", "run_0007", "identity") == []


# The target snapshot reads what the run's canonical types need (ADR-055).
async def test_records_are_counted_by_canonical_type(pool: Pool) -> None:
    store = PostgresEntityStore(pool)
    records = [record("web"), record("api")]
    await store.save_set(set_ref(records), ALPHA, records)
    assert await store.count_entities("contoso-poc", "run_0007") == {"repository": 2}
    assert await store.count_entities("contoso-poc", "run_0008") == {}


async def test_saving_the_same_set_again_writes_nothing(pool: Pool) -> None:
    store = PostgresEntityStore(pool)
    records = [record("api")]
    await store.save_set(set_ref(records), ALPHA, records)
    await store.save_set(set_ref(records), ALPHA, records)
    assert await rows(pool, "SELECT count(*) FROM control.entities") == [(1,)]
    assert await rows(pool, "SELECT count(*) FROM control.entity_sets") == [(1,)]


async def test_a_different_set_for_a_stored_invocation_is_a_conflict(pool: Pool) -> None:
    store = PostgresEntityStore(pool)
    await store.save_set(set_ref([record("api")]), ALPHA, [record("api")])
    changed = [record("api"), record("new")]
    with pytest.raises(EntityConflictError, match="invocation"):
        await store.save_set(set_ref(changed), ALPHA, changed)
    assert await rows(pool, "SELECT count(*) FROM control.entities") == [(1,)]


async def test_one_entity_found_by_two_invocations_is_stored_once(pool: Pool) -> None:
    store = PostgresEntityStore(pool)
    await store.save_set(set_ref([record("api")]), ALPHA, [record("api")])
    await store.save_set(set_ref([record("api")], BETA), BETA, [record("api")])
    assert await rows(pool, "SELECT count(*) FROM control.entities") == [(1,)]
    assert await rows(pool, "SELECT count(*) FROM control.entity_sets") == [(2,)]


async def test_an_entity_that_differs_between_invocations_is_a_conflict(pool: Pool) -> None:
    store = PostgresEntityStore(pool)
    await store.save_set(set_ref([record("api")]), ALPHA, [record("api")])
    other = [record("api", disabled=True), record("web")]
    with pytest.raises(EntityConflictError, match=r"repository:api") as caught:
        await store.save_set(set_ref(other, BETA), BETA, other)
    assert not caught.value.retryable
    assert await rows(pool, "SELECT count(*) FROM control.entities") == [(1,)]
    assert await rows(pool, "SELECT count(*) FROM control.entity_sets") == [(1,)]


async def test_runs_and_tenants_do_not_share_entities(pool: Pool) -> None:
    store = PostgresEntityStore(pool)
    records = [record("api")]
    await store.save_set(set_ref(records), ALPHA, records)
    changed = [record("api", disabled=True)]
    await store.save_set(set_ref(changed, run_id="run_0008"), ALPHA, changed)
    await store.save_set(set_ref(changed, tenant="fabrikam"), ALPHA, changed)
    assert await rows(pool, "SELECT count(*) FROM control.entities") == [(3,)]
    assert await store.find_set("contoso-poc", "run_0008", invocation_id(SKILL, ALPHA)) is not None


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"count": 3}, "count"),
        ({"digest": "sha256:" + "0" * 64}, "digest"),
        ({"invocation_id": invocation_id(SKILL, BETA)}, "scope"),
    ],
)
async def test_set_must_describe_its_records(
    pool: Pool, change: dict[str, Any], message: str
) -> None:
    records = [record("api"), record("web")]
    with pytest.raises(ConfigError, match=message):
        await PostgresEntityStore(pool).save_set(set_ref(records, **change), ALPHA, records)


async def test_one_set_cannot_hold_an_entity_twice(pool: Pool) -> None:
    records = [record("api"), record("api")]
    with pytest.raises(ConfigError, match="more than once"):
        await PostgresEntityStore(pool).save_set(set_ref(records), ALPHA, records)


async def test_unreachable_database_is_a_retryable_store_error(database: str) -> None:
    unreachable = make_conninfo(database, port="1", connect_timeout="1")
    closed: Pool = AsyncConnectionPool(unreachable, min_size=0, max_size=1, timeout=1, open=False)
    await closed.open()
    try:
        with pytest.raises(StoreUnavailableError) as caught:
            await PostgresEntityStore(closed).find_set("contoso-poc", "run_0007", "inv_x")
        assert caught.value.retryable
        with pytest.raises(StoreUnavailableError):
            await PostgresEntityStore(closed).save_set(set_ref([]), ALPHA, [])
    finally:
        await closed.close()
