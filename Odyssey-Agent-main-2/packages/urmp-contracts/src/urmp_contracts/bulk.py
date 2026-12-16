from typing import Annotated, ClassVar, Literal, Self

from pydantic import Field, JsonValue, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.digest import canonical_json, sha256_digest
from urmp_contracts.envelopes import ArtifactRef, ToolError
from urmp_contracts.human import Principal
from urmp_contracts.ids import NonEmpty, OperationId, RunId, Sha256Digest, Slug, ToolName
from urmp_contracts.manifests import Manifest, ManifestOperation
from urmp_contracts.skills import LocalName

# Bulk jobs (doc 10, 7.1 and 2.2; ADR-044). A bulk tool call starts a job under an approved
# manifest; the gateway's job runner pages the provider and writes the rows to the artifact store
# as gzipped JSON lines; the caller reads the job's state with the tool's read-back.
JobId = Annotated[str, Field(pattern=r"^job_[0-9a-f]{24}$")]
JobState = Literal["queued", "running", "succeeded", "failed"]
JSONL_MEDIA_TYPE = "application/x-ndjson+gzip"
SNAPSHOT_SUFFIX, FIND_SUFFIX, STATUS_SUFFIX = ".snapshot", ".find", "_status"


# Each bulk family's tools: bulk.<family>.snapshot starts a job, bulk.<family>.find reads it.
def snapshot_tool(family: str) -> str:
    return f"bulk.{family}{SNAPSHOT_SUFFIX}"


def find_tool(snapshot: str) -> str:
    if not snapshot.startswith("bulk.") or not snapshot.endswith(SNAPSHOT_SUFFIX):
        raise ValueError(f"{snapshot} is not a bulk snapshot tool")
    return snapshot.removesuffix(SNAPSHOT_SUFFIX) + FIND_SUFFIX


def is_bulk(tool: str) -> bool:
    return tool.startswith("bulk.")


# The read tool that reports a bulk job: a snapshot's find tool, or an action's <start>_status
# (ADR-070). Both take the start tool's arguments.
def job_status_tool(tool: str) -> str:
    if not is_bulk(tool):
        raise ValueError(f"{tool} is not a bulk tool")
    return find_tool(tool) if tool.endswith(SNAPSHOT_SUFFIX) else f"{tool}{STATUS_SUFFIX}"


class BulkJob(ContractModel):
    schema_version: ClassVar[str] = "1.0.0"
    job_id: JobId
    tool: ToolName
    state: JobState
    artifact: ArtifactRef | None = None
    error: ToolError | None = None

    @model_validator(mode="after")
    def _outcome_fits_state(self) -> Self:
        if (self.state == "succeeded") != (self.artifact is not None):
            raise ValueError("artifact is set exactly when the job succeeded")
        if (self.state == "failed") != (self.error is not None):
            raise ValueError("error is set exactly when the job failed")
        if self.artifact is not None and self.artifact.records is None:
            raise ValueError("a job's artifact counts its rows")
        return self

    @property
    def done(self) -> bool:
        return self.state in ("succeeded", "failed")


# One bulk job the run plans: an extractor call of one invocation, its tool and arguments.
class SnapshotOperation(ContractModel):
    operation_id: OperationId
    invocation_id: Annotated[str, Field(pattern=r"^inv_[0-9a-f]{24}$")]
    call: LocalName
    tool: ToolName
    args: dict[str, JsonValue]

    @property
    def args_sha256(self) -> str:
        return sha256_digest(canonical_json(self.args))


# The run's bulk jobs, one manifest a human approves once (ADR-044).
class SnapshotPlan(ContractModel):
    schema_version: ClassVar[str] = "1.0.0"
    tenant: Slug
    run_id: RunId
    operations: Annotated[tuple[SnapshotOperation, ...], Field(min_length=1)]
    manifest_hash: Sha256Digest

    @model_validator(mode="after")
    def _sealed(self) -> Self:
        if self.manifest_hash != self.manifest().manifest_hash():
            raise ValueError("manifest_hash does not match the operations")
        return self

    @classmethod
    def seal(cls, tenant: str, run_id: str, operations: tuple[SnapshotOperation, ...]) -> Self:
        manifest = _manifest(tenant, run_id, operations)
        return cls(
            tenant=tenant,
            run_id=run_id,
            operations=operations,
            manifest_hash=manifest.manifest_hash(),
        )

    def manifest(self) -> Manifest:
        return _manifest(self.tenant, self.run_id, self.operations)


def _manifest(tenant: str, run_id: str, operations: tuple[SnapshotOperation, ...]) -> Manifest:
    return Manifest(
        tenant=tenant,
        run_id=run_id,
        kind="snapshot",
        operations=tuple(
            ManifestOperation(
                operation_id=op.operation_id, tool=op.tool, args_sha256=op.args_sha256
            )
            for op in operations
        ),
    )


# What one bulk invocation may run: the approved manifest and its operation per extractor call.
class SnapshotGrant(ContractModel):
    manifest_hash: Sha256Digest
    operations: dict[LocalName, OperationId] = Field(min_length=1)


# The answer to the run's snapshot decision, passed to each domain: grants by invocation when
# approved, none when skipped.
class SnapshotDecision(ContractModel):
    decision_id: NonEmpty
    approved: bool
    grants: dict[NonEmpty, SnapshotGrant] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _grants_when_approved(self) -> Self:
        if not self.approved and self.grants:
            raise ValueError("a skipped snapshot grants nothing")
        return self


# The approve activity's input: the plan a human approved, and who approved it.
class SnapshotApproval(ContractModel):
    plan: SnapshotPlan
    approved_by: Principal

    def decision(self, decision_id: str) -> SnapshotDecision:
        grants: dict[str, dict[str, str]] = {}
        for op in self.plan.operations:
            grants.setdefault(op.invocation_id, {})[op.call] = op.operation_id
        return SnapshotDecision(
            decision_id=decision_id,
            approved=True,
            grants={
                invocation: SnapshotGrant(manifest_hash=self.plan.manifest_hash, operations=ops)
                for invocation, ops in grants.items()
            },
        )
