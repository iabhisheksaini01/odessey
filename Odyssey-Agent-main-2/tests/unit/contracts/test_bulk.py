from typing import Any

import pytest
from pydantic import ValidationError
from urmp_contracts.bulk import (
    BulkJob,
    SnapshotApproval,
    SnapshotDecision,
    SnapshotGrant,
    SnapshotOperation,
    SnapshotPlan,
    find_tool,
    snapshot_tool,
)
from urmp_contracts.envelopes import ArtifactRef, ToolError, ToolErrorCode
from urmp_contracts.ids import make_operation_id
from urmp_contracts.manifests import args_digest
from urmp_contracts.tools.ado import ProjectArgs

pytestmark = pytest.mark.unit

# Bulk jobs and the run's snapshot manifest (doc 10, 7.1; ADR-044).
JOB_ID = "job_" + "0" * 24
INVOCATION = "inv_" + "1" * 24
ARTIFACT = ArtifactRef(
    bucket="contoso-poc-artifacts",
    key="run_0007/bulk.code.repos.snapshot/x.jsonl.gz",
    sha256="sha256:" + "a" * 64,
    size_bytes=10,
    media_type="application/x-ndjson+gzip",
    records=4,
)
FAILURE = ToolError(code=ToolErrorCode.PROVIDER_5XX, message="ado answered 503")
OP = make_operation_id(run_id="run_0007", target_entity=f"{INVOCATION}:repos", action="snapshot")


def job(**changes: Any) -> BulkJob:
    base: dict[str, Any] = {"job_id": JOB_ID, "tool": "bulk.code.repos.snapshot", "state": "queued"}
    return BulkJob.model_validate({**base, **changes})


def operation(project: str = "Payments") -> SnapshotOperation:
    return SnapshotOperation(
        operation_id=OP,
        invocation_id=INVOCATION,
        call="repos",
        tool="bulk.code.repos.snapshot",
        args={"project": project},
    )


def plan(*operations: SnapshotOperation) -> SnapshotPlan:
    return SnapshotPlan.seal("contoso-poc", "run_0007", operations or (operation(),))


class TestBulkJob:
    def test_a_queued_job_has_no_outcome(self) -> None:
        assert not job().done

    def test_a_succeeded_job_carries_its_artifact(self) -> None:
        assert job(state="succeeded", artifact=ARTIFACT).done

    def test_a_failed_job_carries_its_error(self) -> None:
        assert job(state="failed", error=FAILURE).done

    @pytest.mark.parametrize(
        "changes",
        [
            {"state": "succeeded"},
            {"state": "running", "artifact": ARTIFACT},
            {"state": "failed"},
            {"state": "queued", "error": FAILURE},
            {"state": "succeeded", "artifact": ARTIFACT.model_copy(update={"records": None})},
        ],
    )
    def test_an_outcome_that_does_not_fit_the_state_is_refused(
        self, changes: dict[str, Any]
    ) -> None:
        with pytest.raises(ValidationError):
            job(**changes)

    def test_a_job_id_has_a_fixed_shape(self) -> None:
        with pytest.raises(ValidationError):
            job(job_id="job-1")


class TestSnapshotPlan:
    def test_the_operation_hash_is_the_gateways_arguments_digest(self) -> None:
        assert operation().args_sha256 == args_digest(ProjectArgs(project="Payments"))

    def test_the_manifest_is_a_snapshot_of_the_operations(self) -> None:
        sealed = plan()
        manifest = sealed.manifest()
        assert manifest.kind == "snapshot"
        assert [o.tool for o in manifest.operations] == ["bulk.code.repos.snapshot"]
        assert sealed.manifest_hash == manifest.manifest_hash()

    def test_a_plan_whose_hash_does_not_match_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="manifest_hash"):
            SnapshotPlan(
                tenant="contoso-poc",
                run_id="run_0007",
                operations=(operation(),),
                manifest_hash="sha256:" + "0" * 64,
            )

    def test_a_plan_needs_an_operation(self) -> None:
        with pytest.raises(ValidationError):
            SnapshotPlan(
                tenant="contoso-poc",
                run_id="run_0007",
                operations=(),
                manifest_hash=plan().manifest_hash,
            )


class TestSnapshotDecision:
    def test_an_approval_grants_each_invocation_its_operations(self) -> None:
        grant = SnapshotGrant(manifest_hash=plan().manifest_hash, operations={"repos": OP})
        decision = SnapshotDecision(
            decision_id="dec:snapshot", approved=True, grants={INVOCATION: grant}
        )
        assert decision.grants[INVOCATION].operations == {"repos": OP}

    def test_a_skipped_snapshot_grants_nothing(self) -> None:
        grant = SnapshotGrant(manifest_hash=plan().manifest_hash, operations={"repos": OP})
        with pytest.raises(ValidationError, match="grants nothing"):
            SnapshotDecision(decision_id="dec:snapshot", approved=False, grants={INVOCATION: grant})

    def test_a_grant_names_an_operation(self) -> None:
        with pytest.raises(ValidationError):
            SnapshotGrant(manifest_hash=plan().manifest_hash, operations={})


def test_an_approval_grants_each_invocation_its_own_operations() -> None:
    other = "inv_" + "2" * 24
    op = make_operation_id(run_id="run_0007", target_entity=f"{other}:repos", action="snapshot")
    second = operation("Checkout").model_copy(update={"operation_id": op, "invocation_id": other})
    sealed = plan(operation(), second)
    decision = SnapshotApproval(plan=sealed, approved_by="user:approver-1").decision("dec:snapshot")
    assert decision.approved
    assert decision.grants == {
        INVOCATION: SnapshotGrant(manifest_hash=sealed.manifest_hash, operations={"repos": OP}),
        other: SnapshotGrant(manifest_hash=sealed.manifest_hash, operations={"repos": op}),
    }


def test_each_snapshot_tool_has_its_find_tool() -> None:
    assert snapshot_tool("code.repos") == "bulk.code.repos.snapshot"
    assert find_tool("bulk.code.repos.snapshot") == "bulk.code.repos.find"


@pytest.mark.parametrize("name", ["ado.git.list_repos", "bulk.code.repos.find"])
def test_only_a_snapshot_tool_has_a_find_tool(name: str) -> None:
    with pytest.raises(ValueError, match="not a bulk snapshot tool"):
        find_tool(name)
