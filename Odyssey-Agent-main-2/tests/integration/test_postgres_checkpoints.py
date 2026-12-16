import asyncio
from collections.abc import AsyncIterator, Iterator

import psycopg
import pytest
from agent_fakes import OK_BODY, RATE_LIMITED, SPEC, TASK, Tools, agent_run, repo_call
from llm_fakes import Scripted, said, submit
from llm_fakes import gateway as llm_gateway
from postgres_helpers import scratch_database
from urmp_control.agents.template import build_agent_graph
from urmp_control.gateway_client import GatewayToolFailedError
from urmp_control.storage.checkpoints import (
    CheckpointPool,
    checkpoint_pool,
    postgres_checkpointer,
    setup_checkpoints,
)
from urmp_control.storage.migrations import apply_migrations

pytestmark = pytest.mark.integration


@pytest.fixture
def database() -> Iterator[str]:
    with scratch_database() as conninfo:
        yield conninfo


@pytest.fixture
async def pool(database: str) -> AsyncIterator[CheckpointPool]:
    async with await psycopg.AsyncConnection.connect(database) as conn:
        await apply_migrations(conn)
    opened = checkpoint_pool(database, max_size=4)
    await opened.open()
    await setup_checkpoints(opened)
    try:
        yield opened
    finally:
        await opened.close()


def _tables(database: str) -> set[tuple[str, str]]:
    with psycopg.connect(database) as conn:
        rows = conn.execute(
            "SELECT table_schema, table_name FROM information_schema.tables "
            "WHERE table_name LIKE 'checkpoint%'"
        ).fetchall()
    return {(schema, name) for schema, name in rows}


async def test_checkpoint_tables_are_created_in_the_control_schema(
    database: str, pool: CheckpointPool
) -> None:
    assert _tables(database) == {
        ("control", "checkpoints"),
        ("control", "checkpoint_blobs"),
        ("control", "checkpoint_writes"),
        ("control", "checkpoint_migrations"),
    }


async def test_concurrent_setups_do_not_collide(database: str) -> None:
    async with await psycopg.AsyncConnection.connect(database) as conn:
        await apply_migrations(conn)
    pools = [checkpoint_pool(database, max_size=1) for _ in range(4)]
    for opened in pools:
        await opened.open()
    try:
        await asyncio.gather(*(setup_checkpoints(opened) for opened in pools))
    finally:
        for opened in pools:
            await opened.close()
    assert len(_tables(database)) == 4


async def test_setup_needs_the_control_schema(database: str) -> None:
    opened = checkpoint_pool(database, max_size=1)
    await opened.open()
    try:
        with pytest.raises(psycopg.errors.InvalidSchemaName):
            await setup_checkpoints(opened)
    finally:
        await opened.close()


async def test_interrupted_run_resumes_from_postgres_with_a_new_saver(
    database: str, pool: CheckpointPool
) -> None:
    provider = Scripted(said(repo_call()), said(submit({"label": "a", "score": 2})))
    llm = llm_gateway(provider)
    first = build_agent_graph(SPEC, postgres_checkpointer(pool))
    with pytest.raises(GatewayToolFailedError):
        await first.run(agent_run(llm, Tools(RATE_LIMITED)), TASK)

    restarted = checkpoint_pool(database, max_size=2)
    await restarted.open()
    try:
        tools = Tools(OK_BODY)
        second = build_agent_graph(SPEC, postgres_checkpointer(restarted))
        result = await second.run(agent_run(llm, tools), TASK)
        again = await second.run(agent_run(llm_gateway(Scripted()), Tools()), TASK)
    finally:
        await restarted.close()
    assert (result.source, result.steps, result.tool_calls) == ("agent", 2, 1)
    assert (len(provider.calls), len(tools.calls)) == (2, 1)
    assert again == result


async def test_stored_blobs_are_never_pickled(database: str, pool: CheckpointPool) -> None:
    provider = Scripted(said(repo_call()), said(submit({"label": "a", "score": 2})))
    graph = build_agent_graph(SPEC, postgres_checkpointer(pool))
    await graph.run(agent_run(llm_gateway(provider), Tools(OK_BODY)), TASK)
    with psycopg.connect(database) as conn:
        kinds = {
            row[0]
            for table in ("checkpoint_blobs", "checkpoint_writes")
            for row in conn.execute(f"SELECT DISTINCT type FROM control.{table}").fetchall()  # noqa: S608  fixed table names
        }
    assert kinds
    assert "pickle" not in kinds
