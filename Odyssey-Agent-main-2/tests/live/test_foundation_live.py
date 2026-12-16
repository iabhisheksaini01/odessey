import json
import os
import secrets
from pathlib import Path
from typing import Any

import httpx2
import pytest
from ado_replay import real_now
from gateway_fakes import SIGNING_KEY
from gateway_stack import (
    GITHUB_ENV_FILE,
    github_sandbox,
    github_target,
    stack_environ,
    target_org,
    use_local_object_store,
    write_profile,
)
from mcp_helpers import BASE, asgi_transport
from object_store_helpers import s3_client, scratch_bucket
from postgres_helpers import scratch_database
from psycopg_pool import AsyncConnectionPool
from record_ado_fixtures import read_env
from urmp_contracts.foundation import FoundationReport, FoundationSpec
from urmp_contracts.runs import RunRecord
from urmp_contracts.settings import load_settings
from urmp_control.foundation import apply_operation, check_foundation, foundation_caller
from urmp_control.gateway_client import GatewaySessions
from urmp_control.storage.migrations import apply_migrations
from urmp_control.storage.runs import PostgresRunStore
from urmp_gateway.app import gateway_from_settings
from urmp_gateway.storage.ledger import PostgresLedger

# The target foundation (doc 10, 6.3; ADR-043) against the POC GitHub org, through the whole
# gateway built from a profile and the run store it reads approved manifests from. This test
# WRITES to the target org: it plans the org baseline and the custom properties, approves the
# manifest, applies it, and checks again. A second run then finds nothing to do. The property
# values are the golden inventory's projects that are not empty, read at run time.
ADO_ENV_FILE = os.environ.get("URMP_LIVE_ADO_ENV", "")
GOLDEN_FILE = os.environ.get("URMP_LIVE_GOLDEN", "")
pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not (ADO_ENV_FILE and GOLDEN_FILE and GITHUB_ENV_FILE),
        reason="set URMP_LIVE_ADO_ENV, URMP_LIVE_GOLDEN and URMP_LIVE_GITHUB_ENV",
    ),
]
TENANT = "contoso-poc"
APPROVER = "user:live-approver"
WRITES = {"baseline", "property:ado_project", "property:ado_source_url", "property:urmp_managed"}


def projects() -> tuple[str, ...]:
    golden: dict[str, Any] = json.loads(Path(GOLDEN_FILE).read_text("utf-8"))["projects"]
    kept = [
        name
        for name, data in golden.items()
        if any(r["branches"] for r in data["repos"]) or data["pipelines"] or data["work_items"]
    ]
    return tuple(sorted(kept))


def statuses(report: FoundationReport) -> dict[str, str]:
    return {c.id: c.status for c in report.checks}


async def check(
    sessions: GatewaySessions, spec: FoundationSpec, run_id: str, names: tuple[str, ...]
) -> FoundationReport:
    async with sessions.session(foundation_caller(TENANT, run_id)) as tools:
        return await check_foundation(tools, spec, tenant=TENANT, run_id=run_id, projects=names)


async def apply(sessions: GatewaySessions, report: FoundationReport) -> None:
    for operation in report.operations:
        caller = foundation_caller(
            TENANT, report.run_id, manifest_hash=report.manifest_hash,
            operation_id=operation.operation_id,
        )  # fmt: skip
        async with sessions.session(caller) as tools:
            await apply_operation(tools, operation)


def record(run_id: str, github_org: str) -> RunRecord:
    return RunRecord(
        tenant=TENANT,
        run_id=run_id,
        source="azure-devops:contoso-source",
        target=f"github:{github_org}",
        skill_pack="urmp-skills@0.0.0#sha256:" + "0" * 64,
        started_by="user:live-test",
        workflow_id=f"{TENANT}.{run_id}.discover",
    )


async def test_the_foundation_is_applied_once_and_then_found_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = read_env(Path(ADO_ENV_FILE))
    org = seed["ORG_NAME"]
    github_org, github_env = github_target(Path(GITHUB_ENV_FILE))
    sandbox = github_sandbox(Path(GITHUB_ENV_FILE))
    names = projects()

    def live_orgs(raw: dict[str, Any]) -> None:
        raw["source"]["org_url"] = f"https://dev.azure.com/{org}"
        raw["gateway"]["allowed_scopes"]["ado_orgs"] = [org]
        target_org(raw, github_org, sandbox)

    use_local_object_store(monkeypatch)
    with scratch_database() as dsn, scratch_bucket(s3_client()) as bucket:
        env = {**stack_environ(dsn), "URMP_ADO_PAT": seed["AZURE_DEVOPS_EXT_PAT"], **github_env}
        settings = load_settings(write_profile(tmp_path / "p.yaml", bucket, live_orgs), env)
        spec = FoundationSpec.of(settings.target)
        first_run, second_run = (f"run_live{secrets.token_hex(4)}" for _ in range(2))
        async with AsyncConnectionPool(dsn, min_size=1, max_size=2) as pool:
            async with pool.connection() as conn:
                await apply_migrations(conn)
            store = PostgresRunStore(pool)
            for run_id in (first_run, second_run):
                await store.start(record(run_id, github_org))
            async with (
                gateway_from_settings(settings, env) as gw,
                asgi_transport(gw) as transport,
            ):
                sessions = GatewaySessions(
                    f"{BASE}/mcp",
                    SIGNING_KEY,
                    ttl_seconds=300,
                    clock=real_now,
                    timeout=httpx2.Timeout(30.0),
                    transport=transport,
                )
                before = await check(sessions, spec, first_run, names)
                manifest = before.manifest()
                if manifest is not None:
                    await store.save_manifest(manifest)
                    await store.approve_manifest(
                        TENANT, first_run, manifest.manifest_hash(), APPROVER
                    )
                    await apply(sessions, before)
                after = await check(sessions, spec, first_run, names)
                again = await check(sessions, spec, second_run, names)
            rows = await PostgresLedger(pool).read()
    planned = {c.id for c in before.checks if c.status == "change"}
    assert planned <= WRITES
    assert after.operations == ()
    assert again.operations == ()
    assert {key: statuses(again)[key] for key in WRITES} == dict.fromkeys(WRITES, "ok")
    # Each approved write was sent once: the gateway records it started, then ok.
    written = [
        (r.entry.tool, r.entry.outcome)
        for r in rows
        if not r.entry.dry_run and r.entry.manifest_hash is not None
    ]
    assert written == [(op.tool, step) for op in before.operations for step in ("started", "ok")]
