from typing import Annotated, ClassVar, Literal, Self

from pydantic import Field, JsonValue, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.digest import canonical_json, sha256_digest
from urmp_contracts.envelopes import FieldChange
from urmp_contracts.human import Principal
from urmp_contracts.ids import NonEmpty, OperationId, RunId, Sha256Digest, Slug, ToolName
from urmp_contracts.manifests import Manifest, ManifestOperation
from urmp_contracts.settings import (
    GitHubLogin,
    GitHubOrg,
    TargetBaseline,
    TargetProperty,
    TargetSettings,
)

# The target foundation (doc 10, 6.3; ADR-043): what the target org must hold before anything is
# migrated into it. The check reads the org and plans each write as a dry run; the writes form one
# manifest that a human approves or skips. What the platform cannot set up itself (the sandbox
# org, the GEI user's migrator role) is reported and does not stop the run.

# ok: as wanted. change: a planned write sets it. missing: not there and not the platform's to
# create. unverified: named in the profile, not checked yet. conflict: there, but in a shape the
# platform will not change on its own.
CheckStatus = Literal["ok", "change", "missing", "unverified", "conflict"]
CheckId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_$#:.-]{1,120}$")]
OPEN_STATUSES: frozenset[str] = frozenset({"missing", "unverified", "conflict"})


# The part of the profile's target the foundation needs, without the credentials.
class FoundationSpec(ContractModel):
    org: GitHubOrg
    baseline: TargetBaseline
    custom_properties: tuple[TargetProperty, ...] = ()
    sandbox_org: GitHubOrg | None = None
    gei_user: GitHubLogin | None = None

    @classmethod
    def of(cls, target: TargetSettings) -> Self:
        return cls(
            org=target.org,
            baseline=target.baseline,
            custom_properties=target.custom_properties,
            sandbox_org=target.sandbox_org,
            gei_user=target.gei_user,
        )


class FoundationCheck(ContractModel):
    id: CheckId
    status: CheckStatus
    detail: Annotated[str, Field(min_length=1, max_length=500)]
    # Ledger ids of the reads and dry runs the status rests on.
    evidence: tuple[NonEmpty, ...] = ()


# One planned write: the exact arguments the gateway validates, and what the dry run showed.
class FoundationOperation(ContractModel):
    operation_id: OperationId
    check: CheckId
    tool: ToolName
    args: dict[str, JsonValue]
    would: Literal["create", "update"]
    diff: tuple[FieldChange, ...] = ()

    # The hash args_digest gives for the validated arguments; args is their JSON dump.
    @property
    def args_sha256(self) -> str:
        return sha256_digest(canonical_json(self.args))


class FoundationReport(ContractModel):
    schema_version: ClassVar[str] = "1.0.0"
    tenant: Slug
    run_id: RunId
    org: GitHubOrg
    checks: tuple[FoundationCheck, ...]
    operations: tuple[FoundationOperation, ...] = ()
    manifest_hash: Sha256Digest | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        ids = [c.id for c in self.checks]
        if len(ids) != len(set(ids)):
            raise ValueError("a check id appears twice")
        changing = {c.id for c in self.checks if c.status == "change"}
        planned = {op.check for op in self.operations}
        if planned != changing:
            raise ValueError("every change check has an operation, and only those")
        manifest = self.manifest()
        expected = manifest.manifest_hash() if manifest else None
        if self.manifest_hash != expected:
            raise ValueError("manifest_hash does not match the operations")
        return self

    def manifest(self) -> Manifest | None:
        if not self.operations:
            return None
        return Manifest(
            tenant=self.tenant,
            run_id=self.run_id,
            kind="foundation",
            operations=tuple(
                ManifestOperation(
                    operation_id=op.operation_id, tool=op.tool, args_sha256=op.args_sha256
                )
                for op in self.operations
            ),
        )

    def open_items(self) -> tuple[FoundationCheck, ...]:
        return tuple(c for c in self.checks if c.status in OPEN_STATUSES)


# The apply activity's input: the report a human approved, and who approved it.
class FoundationApproval(ContractModel):
    report: FoundationReport
    approved_by: Principal

    @model_validator(mode="after")
    def _has_a_manifest(self) -> Self:
        if self.report.manifest_hash is None:
            raise ValueError("a report without operations has nothing to approve")
        return self


# In the run's result: the check, the answer to it, and the check made again after the writes.
class FoundationResult(ContractModel):
    report: FoundationReport
    decision: Literal["apply", "skip"] | None = None
    decided_by: Principal | None = None
    after: FoundationReport | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if (self.decision is None) != (self.report.manifest_hash is None):
            raise ValueError("a decision is made exactly when there is a manifest")
        if (self.decision is None) != (self.decided_by is None):
            raise ValueError("decided_by is set exactly when a decision is made")
        if (self.after is not None) != (self.decision == "apply"):
            raise ValueError("after is set exactly when the writes were applied")
        return self
