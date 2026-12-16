from typing import Annotated, ClassVar, Literal, Self

from pydantic import AwareDatetime, Field, JsonValue, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.digest import canonical_json, sha256_digest
from urmp_contracts.human import RequestKind
from urmp_contracts.ids import NonEmpty, OperationId, RunId, Sha256Digest, Slug, ToolName


# A write's arguments as the gateway validated them, hashed. The manifest records it and the
# gateway compares it, so control and gateway hash the same way (doc 10, 2.6 and 10.3).
def args_digest(args: ContractModel) -> str:
    return arguments_digest(args.model_dump(mode="json"))


# The same hash of arguments stored as JSON, as execution reads them back (ADR-067).
def arguments_digest(args: dict[str, JsonValue]) -> str:
    return sha256_digest(canonical_json(args))


# A plan operation also says what it does and what it waits for (doc 10, 10.4; ADR-060); the
# foundation and snapshot manifests leave those out, so their hashes are unchanged.
class ManifestOperation(ContractModel):
    operation_id: OperationId
    tool: ToolName
    args_sha256: Sha256Digest
    level: Annotated[int, Field(ge=0, le=11)] | None = None
    entity: NonEmpty | None = None
    kind: NonEmpty | None = None
    target: NonEmpty | None = None
    # The request the dry run would send, hashed; None for a delete, which has no body.
    body_sha256: Sha256Digest | None = None
    depends_on: tuple[OperationId, ...] | None = None


# An answer given in the run, as the plan was sealed with it.
class SealedDecision(ContractModel):
    id: NonEmpty
    kind: RequestKind
    choice: NonEmpty
    by: NonEmpty
    at: AwareDatetime
    reason: NonEmpty | None = None


# What a plan was planned under (doc 10, 10.4; ADR-060). Any change makes a new hash, which
# needs approval again.
class PlanContext(ContractModel):
    manifest_version: Literal[1] = 1
    source: NonEmpty
    target: NonEmpty
    topology: NonEmpty | None = None
    excluded: tuple[NonEmpty, ...] = ()
    skill_pack: NonEmpty
    rules: tuple[NonEmpty, ...] = ()
    gateway_version: NonEmpty
    gateway_policy: Sha256Digest
    approvals_required: Annotated[int, Field(ge=1)] = 1
    decisions: tuple[SealedDecision, ...] = ()
    # The plan review's findings, by digest: approval covers what the reviewer reported (ADR-061).
    review_sha256: Sha256Digest | None = None
    # Pending rules a human deferred: left out of this plan, on record (ADR-062). None when there
    # are none, so plans sealed before keep their hash.
    deferred: tuple[NonEmpty, ...] | None = None
    # The rule library's versions the plan used, as rule_id@version: what its receipts pin
    # (ADR-066). None when there are none, so plans sealed before keep their hash.
    library_rules: tuple[NonEmpty, ...] | None = None


# What a rollback undoes (doc 10, 12.4; ADR-078): the creates of an executed plan, from a level
# up, as one approver asked, with why. Part of the hash, so the approval covers exactly this.
class RollbackContext(ContractModel):
    undoes: Sha256Digest
    from_level: Annotated[int, Field(ge=0, le=11)] = 0
    requested_by: NonEmpty
    reason: NonEmpty


# The writes a human approves, sealed by its hash: manifest_hash = sha256(JCS(manifest)) (doc 10,
# 10.3). The gateway runs an execute call only for an operation in an approved manifest of the
# caller's run, with the arguments it lists (ADR-043). kind is "foundation" (6.3), "snapshot",
# the bulk reads of discovery (7.1, ADR-044), or "plan", the org plan's writes (10.3, ADR-059).
class Manifest(ContractModel):
    schema_version: ClassVar[str] = "1.5.0"
    tenant: Slug
    run_id: RunId
    kind: Literal["foundation", "snapshot", "plan", "sandbox", "rollback"]
    operations: tuple[ManifestOperation, ...] = Field(min_length=1)
    plan: PlanContext | None = None
    rollback: RollbackContext | None = None

    @model_validator(mode="after")
    def _operations_are_unique(self) -> Self:
        ids = [op.operation_id for op in self.operations]
        if len(ids) != len(set(ids)):
            raise ValueError("an operation id appears twice")
        if (self.kind == "plan") != (self.plan is not None):
            raise ValueError("a plan manifest, and only a plan manifest, has a plan context")
        if (self.kind == "rollback") != (self.rollback is not None):
            raise ValueError("only a rollback manifest, and every one, says what it undoes")
        if self.kind in ("plan", "rollback") and ids != sorted(ids):
            raise ValueError(f"a {self.kind} manifest lists its operations by id")
        return self

    # Unset fields are left out, so the plan fields leave other kinds' hashes as they were.
    def manifest_hash(self) -> str:
        return sha256_digest(canonical_json(self.model_dump(mode="json", exclude_none=True)))
