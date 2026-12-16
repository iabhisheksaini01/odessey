from typing import Annotated

from pydantic import Field

from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import ArtifactRef, Precondition, WouldAction
from urmp_contracts.ids import NonEmpty, OperationId, RunId, Sha256Digest, Slug, ToolName

# The dry run of every write (doc 10, 10.3; ADR-059): each planned operation sent through the
# gateway with dry_run=true, in plan order. What would create, update or delete is sealed in an
# unapproved plan manifest; noop, conflict and blocked operations are kept beside it.
Count = Annotated[int, Field(ge=0)]


class OpDryRun(ContractModel):
    operation_id: OperationId
    kind: NonEmpty
    entity: NonEmpty
    target: NonEmpty
    wave: Count | None = None
    tool: ToolName | None = None
    would: WouldAction
    args_sha256: Sha256Digest | None = None
    # The request it would send, hashed (doc 10, 10.4); None for a delete or when nothing sends.
    body_sha256: Sha256Digest | None = None
    detail: NonEmpty | None = None
    preconditions: tuple[Precondition, ...] = ()


class DryRunPlan(ContractModel):
    tenant: Slug
    run_id: RunId
    pack: NonEmpty


class DryRunSummary(ContractModel):
    tenant: Slug
    run_id: RunId
    operations: Count
    would: dict[NonEmpty, Count]
    blocked: tuple[OpDryRun, ...] = ()
    conflicts: tuple[OpDryRun, ...] = ()
    # The unapproved plan manifest's hash; None when nothing would be written.
    manifest_hash: Sha256Digest | None = None
    artifact: ArtifactRef
