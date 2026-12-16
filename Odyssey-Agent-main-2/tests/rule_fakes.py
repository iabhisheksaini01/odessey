import math
from datetime import UTC, datetime
from typing import Any

import yaml
from discovery_fakes import RESERVED, TENANT
from extraction_rig import PACK
from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from urmp_contracts.digest import sha256_digest
from urmp_contracts.rule_scenarios import ChosenScenario, load_scenarios
from urmp_contracts.rules import (
    EMBED_DIMENSIONS,
    CaseOutcome,
    RuleEmbedding,
    RuleRef,
    RuleValidation,
    RuleVersion,
)
from urmp_contracts.runs import RunRecord, endpoint
from urmp_control.storage.rules import PostgresRuleStore
from urmp_control.storage.runs import PostgresRunStore

# Library rules for the tests of search_existing_rule (doc 10, 11.2; ADR-064): the reserved-names
# path restriction the scripted Mapping Agent proposes, stored and approved as 11.3 and 11.4
# will once a sandbox run passes.
Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]


# The signature the reserved-names push policy has once its map rule is gone: ADO's built-in
# policy type id, read from the pack rather than copied.
def _reserved_signature() -> str:
    path = PACK.root / "mappings" / "ado__canonical" / "push-policy.map.yaml"
    rules = yaml.safe_load(path.read_text("utf-8"))["rules"]
    (reserved,) = [rule for rule in rules if rule["id"] == "push_policy#reserved_names"]
    return f"ado.policy:{reserved['match']['type_id']}"


RESERVED_SIGNATURE = _reserved_signature()
AT = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
RULE_EMIT: dict[str, Any] = {
    "proposed_ir": {"entity": "push_policy", "blocked_paths": RESERVED},
    "github_lowering": {"ruleset_rule": "file_path_restriction", "level": "organization",
                        "target": "repositories in the item's scope"},
}  # fmt: skip


def library_rule(rule_id: str, signature: str, emit: dict[str, Any] = RULE_EMIT) -> RuleVersion:
    return RuleVersion.model_validate({
        "rule_id": rule_id, "version": 1, "kind": "mapping", "source_signature": signature,
        "provider_pair": "azure-devops->github", "scope": f"tenant:{TENANT}", "emit": emit,
        "lowering": "emulated",
        "origin": {"agent": "mapping_agent", "run_id": "run_0001", "model": "fast",
                   "prompt_version": "mapping_agent@1"},
        "evidence": "entity: push_policy\nsignature: ado.policy.reserved\ntype_id: text",
    })  # fmt: skip


async def approve_rule(
    pool: Pool, rule: RuleVersion, vector: tuple[float, ...] | None = None
) -> None:
    store = PostgresRuleStore(pool)
    ref = RuleRef(rule_id=rule.rule_id, version=rule.version)
    await store.add(rule)
    await store.set_status(ref, "pending_approval")
    await store.record_validation(RuleValidation(
        rule_id=rule.rule_id, version=rule.version, sandbox_run_id="sbx_1",
        scenario="blocks-reserved", result="passed", at=AT,
    ))  # fmt: skip
    await store.set_status(ref, "approved", approved_by="user:rule-approver", at=AT)
    if vector is not None:
        await store.save_embedding(RuleEmbedding(
            rule_id=rule.rule_id, version=rule.version, model="embed-model", vector=vector,
            text_sha256="sha256:" + "b" * 64,
        ))  # fmt: skip


# A version judged in the sandbox under a pack (an older one by default): its cases' results
# recorded, and the status they lead to; all passed and then rejected is a rule approver's no.
OLD_PACK = "skills@0.0.1#sha256:" + "0" * 64


async def judged(
    pool: Pool, rule: RuleVersion, results: list[CaseOutcome], pack: str = OLD_PACK
) -> RuleRef:
    store = PostgresRuleStore(pool)
    ref = RuleRef(rule_id=rule.rule_id, version=rule.version)
    run_id = f"run_sbx{rule.version}"
    await store.add(rule)
    await PostgresRunStore(pool).start(RunRecord(
        tenant=TENANT, run_id=run_id, source=endpoint("rule-library", TENANT),
        target=endpoint("github", "contoso-sandbox"), skill_pack=pack,
        started_by="user:ops-1", workflow_id=f"w-{run_id}", kind="rule_validation",
    ))  # fmt: skip
    scenario = load_scenarios(PACK.root)["file_path_restriction"]
    chosen = ChosenScenario(rule=ref, scenario=scenario, origin="pack",
                            scenario_sha256=sha256_digest(b"scenario"))  # fmt: skip
    await store.save_validation_run(TENANT, run_id, chosen)
    await store.approve_validation_run(TENANT, run_id, "user:rule-approver-1", AT)
    for number, result in enumerate(results):
        await store.record_validation(RuleValidation(
            rule_id=rule.rule_id, version=rule.version, sandbox_run_id=run_id,
            scenario=f"s#{number}", result=result, at=AT,
        ))  # fmt: skip
    if "failed" in results:
        await store.set_status(ref, "rejected")
    elif results and set(results) == {"passed"}:
        await store.set_status(ref, "pending_approval")
        await store.set_status(ref, "rejected")
    return ref


def unit(*weights: float) -> tuple[float, ...]:
    padded = [*weights, *([0.0] * (EMBED_DIMENSIONS - len(weights)))]
    norm = math.sqrt(sum(w * w for w in padded))
    return tuple(w / norm for w in padded)
