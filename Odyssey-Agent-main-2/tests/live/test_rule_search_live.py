import os
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from llm_fakes import MemoryLlmCallStore
from postgres_helpers import scratch_database
from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from repo_layout import REPO_ROOT
from urmp_contracts.rules import (
    EMBED_DIMENSIONS,
    RuleEmbedding,
    RuleRef,
    RuleValidation,
    RuleVersion,
)
from urmp_contracts.settings import RuleSearchSettings, load_settings
from urmp_control.engines.rule_search import EVIDENCE_VERSION, evidence_digest, grade, rule_evidence
from urmp_control.llm.gateway import LlmGateway
from urmp_control.llm.providers import llm_gateway_from_settings
from urmp_control.llm.types import CallContext
from urmp_control.storage.migrations import apply_migrations
from urmp_control.storage.rules import PostgresRuleStore
from urmp_secrets.env import EnvSecretBackend

# search_existing_rule (doc 10, 11.2; ADR-064) with the example profile's real embed model and
# the local Postgres: does the evidence text rank a policy of the same kind above an unrelated
# one? Nothing is replayed.
pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(not os.environ.get("GEMINI_API_KEY"), reason="set GEMINI_API_KEY"),
]

Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]
EXAMPLE = REPO_ROOT / "config" / "profiles" / "example.yaml"
AT = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
PAIR = "azure-devops->github"
TENANT = "contoso-poc"
REVIEWERS: dict[str, Any] = {
    "isEnabled": True,
    "isBlocking": True,
    "settings": {
        "minimumApproverCount": 2, "creatorVoteCounts": False, "allowDownvotes": False,
        "resetOnSourcePush": True,
        "scope": [{"refName": "refs/heads/main", "matchKind": "exact", "repositoryId": "r-1"}],
    },
}  # fmt: skip
REWORDED: dict[str, Any] = {
    "isEnabled": True,
    "isBlocking": False,
    "settings": {
        "minimumApproverCount": 1, "creatorVoteCounts": True, "allowDownvotes": False,
        "resetOnSourcePush": False, "resetRejectionsOnSourcePush": True,
        "scope": [{"refName": "refs/heads/develop", "matchKind": "prefix", "repositoryId": None}],
    },
}  # fmt: skip
UNRELATED: dict[str, Any] = {
    "isEnabled": True,
    "isBlocking": True,
    "settings": {
        "buildDefinitionId": 12, "queueOnSourceUpdateOnly": True, "manualQueueOnly": False,
        "validDuration": 720, "displayName": "CI build",
        "filenamePatterns": ["/src/*"],
    },
}  # fmt: skip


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
async def gateway() -> AsyncIterator[LlmGateway]:
    settings = load_settings(EXAMPLE, {}).llm
    backends = {"env": EnvSecretBackend(os.environ)}
    async with httpx.AsyncClient(timeout=120) as http:
        yield llm_gateway_from_settings(settings, http, backends, MemoryLlmCallStore())


CALL = CallContext(
    tenant=TENANT, run_id="run_0001", agent="rule_search", invocation_id="rules:live",
    prompt_version=EVIDENCE_VERSION,
)  # fmt: skip


async def test_a_policy_of_the_same_kind_ranks_above_an_unrelated_one(
    pool: Pool, gateway: LlmGateway
) -> None:
    model = gateway.embed_model
    assert model is not None
    stored = rule_evidence("policy", "ado.policy:min-reviewers", REVIEWERS)
    reworded = rule_evidence("policy", "ado.policy:min-reviewers-v2", REWORDED)
    unrelated = rule_evidence("policy", "ado.policy:build", UNRELATED)
    rule_vector, reworded_vector, unrelated_vector = await gateway.embed(
        [stored, reworded, unrelated], CALL, EMBED_DIMENSIONS
    )
    store = PostgresRuleStore(pool)
    rule = RuleVersion.model_validate({
        "rule_id": "rule:ado.policy.min-reviewers", "version": 1, "kind": "mapping",
        "source_signature": "ado.policy:min-reviewers", "provider_pair": PAIR,
        "scope": f"tenant:{TENANT}", "emit": {"proposed_ir": {"min_approvals": 2}},
        "lowering": "native",
        "origin": {"agent": "mapping_agent", "run_id": "run_0001", "model": "fast",
                   "prompt_version": "mapping_agent@1"},
        "evidence": stored,
    })  # fmt: skip
    ref = RuleRef(rule_id=rule.rule_id, version=1)
    await store.add(rule)
    await store.set_status(ref, "pending_approval")
    await store.record_validation(RuleValidation(
        rule_id=rule.rule_id, version=1, sandbox_run_id="sbx_live", scenario="blocks-merge",
        result="passed", at=AT,
    ))  # fmt: skip
    await store.set_status(ref, "approved", approved_by="user:rule-approver", at=AT)
    await store.save_embedding(RuleEmbedding(
        rule_id=rule.rule_id, version=1, model=model, vector=rule_vector,
        text_sha256=evidence_digest(stored),
    ))  # fmt: skip

    async def similarity(vector: tuple[float, ...]) -> float:
        (found,) = await store.nearest(
            vector, model=model, provider_pair=PAIR, tenant=TENANT, kind="mapping"
        )
        return found.similarity

    close, far = await similarity(reworded_vector), await similarity(unrelated_vector)
    print(f"\nsimilarity reworded={close:.3f} unrelated={far:.3f}")
    assert close > far
    near = await store.nearest(
        reworded_vector, model=model, provider_pair=PAIR, tenant=TENANT, kind="mapping"
    )
    match = grade(reworded, [], near, RuleSearchSettings())
    print(f"reworded item: {match.outcome}, examples {len(match.examples)}")
