from typing import Annotated

from pydantic import Field

from urmp_contracts.base import ContractModel
from urmp_contracts.canonical.entity import Principal
from urmp_contracts.envelopes import ArtifactRef
from urmp_contracts.ids import EntityId, NonEmpty, RunId, Slug

# Effective access in the run (doc 10, 8.4; ADR-054). The compute step writes the access matrix
# and names every principal whose GitHub role would be wider than its ADO permissions; a human
# decides each, and the record step stores the derived records with the answers applied.
Count = Annotated[int, Field(ge=0)]


class ComputeAccess(ContractModel):
    tenant: Slug
    run_id: RunId
    pack: NonEmpty


class Widening(ContractModel):
    principal: Principal
    name: NonEmpty
    repositories: Annotated[tuple[NonEmpty, ...], Field(min_length=1)]


class AccessSummary(ContractModel):
    tenant: Slug
    run_id: RunId
    identities: Count
    repositories: Count
    grants: Count
    flagged: Count
    bypasses: Count
    rules: dict[NonEmpty, Count]
    matrix: ArtifactRef | None = None
    widening: tuple[Widening, ...] = ()
    # Principals a human narrowed from admin to maintain.
    downgraded: tuple[EntityId, ...] = ()


class RecordAccess(ContractModel):
    tenant: Slug
    run_id: RunId
    pack: NonEmpty
    downgraded: tuple[EntityId, ...] = ()
