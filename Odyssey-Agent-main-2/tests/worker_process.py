import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx2
from ado_replay import real_now
from discovery_fakes import DOMAINS, FOUNDATION, TENANT, ByScope, WithTopology
from llm_fakes import BUDGETS, GUARDS, RETRY, routes
from object_store_helpers import s3_client
from psycopg_pool import AsyncConnectionPool
from temporalio.client import Client
from urmp_contracts.providers import REGIONS_FILE, load_ado_regions
from urmp_contracts.settings import AgentLimits
from urmp_contracts.skill_pack import load_skill_pack
from urmp_control.gateway_client import GatewaySessions
from urmp_control.llm.gateway import LlmGateway, Runtime
from urmp_control.storage.artifacts import S3Artifacts
from urmp_control.storage.checkpoints import checkpoint_pool, postgres_checkpointer
from urmp_control.storage.entities import PostgresEntityStore
from urmp_control.storage.execution import PostgresExecutionStore
from urmp_control.storage.llm_calls import PostgresLlmCallStore
from urmp_control.storage.notifications import PostgresNotificationStore
from urmp_control.storage.rules import PostgresRuleStore
from urmp_control.storage.runs import PostgresRunStore
from urmp_control.temporal.activities import DiscoveryDeps, RuleLibrary
from urmp_control.temporal.payloads import data_converter
from urmp_control.temporal.worker import discovery_worker
from urmp_control.tokens import load_signing_key

# A control worker in a process of its own, for the tests that kill it (doc 10, Phase 5 exit;
# ADR-039). It runs the real workflows, activities, stores and agent checkpoints, and reaches the
# gateway over HTTP as a deployed worker does. The model is the only fake. The test applies the
# migrations before it starts one, and passes the key its gateway trusts in KEY_ENV.
READY = "ready"
KEY_ENV = "URMP_TEST_SIGNING_KEY"


async def serve(config: dict[str, Any]) -> None:
    dsn = config["dsn"]
    pool = AsyncConnectionPool(dsn, min_size=1, max_size=4, open=False)
    checkpoints = checkpoint_pool(dsn, max_size=4)
    await pool.open()
    await checkpoints.open()
    sessions = GatewaySessions(
        config["gateway_url"],
        load_signing_key(os.environ[KEY_ENV]),
        ttl_seconds=config["token_seconds"],
        clock=real_now,
        timeout=httpx2.Timeout(10.0),
    )
    llm = LlmGateway(
        routes(WithTopology(ByScope(delay=config["model_delay"]))),
        PostgresLlmCallStore(pool),
        budgets=BUDGETS,
        guards=GUARDS,
        retry=RETRY,
        runtime=Runtime(),
    )
    pack = load_skill_pack(Path(config["pack"]))
    deps = DiscoveryDeps(
        tenant=TENANT,
        source_provider=config["source_provider"],
        pack=pack,
        sessions=sessions,
        llm=llm,
        checkpointer=postgres_checkpointer(checkpoints),
        entities=PostgresEntityStore(pool),
        limits=AgentLimits(),
        runs=PostgresRunStore(pool),
        source=config["source"],
        target=config["target"],
        regions=load_ado_regions(pack.root / REGIONS_FILE),
        target_emu=False,
        foundation=FOUNDATION,
        artifacts=S3Artifacts(client=s3_client(), bucket=config["bucket"]),
        domains=DOMAINS,
        rules=RuleLibrary(
            PostgresRuleStore(pool),
            f"{config['source_provider']}->{config['target'].split(':')[0]}",
        ),
        execution=PostgresExecutionStore(pool),
    )
    client = await Client.connect(
        config["temporal"], namespace=config["namespace"], data_converter=data_converter(100_000)
    )
    notifications = PostgresNotificationStore(pool)
    async with discovery_worker(client, config["queue"], deps, notifications):
        print(READY, flush=True)
        await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(serve(json.loads(sys.argv[1])))
