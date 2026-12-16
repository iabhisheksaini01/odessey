import asyncio

import pytest
from discovery_fakes import CASES, tenant_output
from discovery_rig import DISCOVER_SECONDS, rig, run_input, waiting
from urmp_contracts.bulk import find_tool
from urmp_contracts.human import Abort
from urmp_control.snapshots import BULK_EXTRACTOR, JOB_READER
from urmp_control.temporal.workflows import SNAPSHOT_DECISION, DiscoverPlanOrg
from urmp_gateway.runner import BULK_RUNNER

pytestmark = pytest.mark.integration

# Extraction modes in WF1 (doc 10, 7.1; ADR-044): the domain supervisor picks bulk for each
# scope, one decision approves the run's snapshot manifest, the gateway's job runner pages the
# recorded org into the local RustFS, and the extractor maps the rows control reads back. Only
# the model is scripted.
SNAPSHOT = "bulk.code.repos.snapshot"
APPROVE = "approve"
SKIP = "skip"


async def test_an_approved_snapshot_extracts_the_rows_the_job_wrote() -> None:
    async with rig(mode="bulk") as r:
        result = await r.discover(run_input(), snapshot=APPROVE)
        (code,) = result.domains
        assert (code.sets, code.by_source, code.failures) == (len(CASES), {"bulk": len(CASES)}, ())
        stored = await r.rows("SELECT record FROM control.entities ORDER BY entity_id")
        want = sorted(
            (rec for case in CASES for rec in tenant_output(case)["records"]),
            key=lambda rec: str(rec["id"]),
        )
        assert [row[0] for row in stored] == want
        assert result.snapshot is not None
        assert result.snapshot.approved
        assert len(result.snapshot.grants) == len(CASES)
        # Each job was started once by the bulk extractor, paged once by the runner, and read
        # by the job reader until it ended.
        by = [(row.entry.principal, row.entry.tool, row.entry.outcome) for row in r.ledger.rows()]
        assert by.count((BULK_EXTRACTOR, SNAPSHOT, "ok")) == len(CASES)
        assert by.count((BULK_RUNNER, SNAPSHOT, "ok")) == len(CASES)
        assert {t for p, t, _ in by if p == JOB_READER} == {find_tool(SNAPSHOT)}
        # The repositories came from the snapshot; the extractor still read the wikis.
        assert r.discovery_calls("ado.git.list_repos") == []
        assert r.discovery_calls("ado.wiki.list_wikis") == ["ok"] * len(CASES)
        manifests = await r.rows("SELECT kind, approved_by FROM control.manifests ORDER BY kind")
        assert ("snapshot", "user:approver-1") in manifests


async def test_a_skipped_snapshot_starts_no_job_and_reports_the_scopes_skipped() -> None:
    async with rig(mode="bulk") as r:
        result = await r.discover(run_input(), snapshot=SKIP)
        (code,) = result.domains
        assert (code.sets, code.records) == (0, 0)
        assert len(code.skipped) == len(CASES)
        assert all(f"bulk skipped by {SNAPSHOT_DECISION}" in s.reason for s in code.skipped)
        assert result.snapshot is not None
        assert not result.snapshot.approved
        assert r.calls(SNAPSHOT) == []


async def test_an_abort_during_the_snapshot_decision_ends_with_the_plan_and_no_domains() -> None:
    async with rig(mode="bulk") as r:
        run = run_input()
        handle = await r.begin(run)
        await waiting(handle, [SNAPSHOT_DECISION])
        await handle.signal(DiscoverPlanOrg.abort, Abort(reason="not now", by="user:ops-1"))
        result = await asyncio.wait_for(handle.result(), timeout=DISCOVER_SECONDS)
        assert (result.status, result.abort_reason, result.domains) == ("aborted", "not now", ())
        assert result.pack is not None
        assert result.snapshot is None
        assert r.calls(SNAPSHOT) == []


# Without a bulk invocation the run asks no snapshot decision.
async def test_a_run_without_bulk_invocations_asks_no_snapshot_decision() -> None:
    async with rig() as r:
        result = await r.discover(run_input())
        assert result.snapshot is None
        asked = {a.key for a in result.answers}
        assert SNAPSHOT_DECISION not in asked
