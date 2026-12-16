from typing import Annotated, Literal

from pydantic import Field

from urmp_contracts.base import ContractModel
from urmp_contracts.human import Principal, RunStatus
from urmp_contracts.ids import NonEmpty, RunId, Slug

# A run as control.runs holds it (doc 10, 5.4 and Storage 1; ADR-038). What is fixed at start is
# here; the status moves on. Topology is decided in Phase 6.

Endpoint = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]*:[A-Za-z0-9._-]+$")]
PinnedPack = Annotated[
    str, Field(pattern=r"^[a-z0-9][a-z0-9._-]*@[0-9]+\.[0-9]+\.[0-9]+#sha256:[0-9a-f]{64}$")
]
Topology = Literal["A", "B", "C"]
# A migration, or the sandbox validation of a learned rule (ADR-065).
RunKind = Literal["migration", "rule_validation"]


def endpoint(provider: str, org: str) -> str:
    return f"{provider}:{org}"


def endpoint_org(value: str) -> str:
    return value.split(":", 1)[1]


def pinned_pack(ref: str, digest: str) -> str:
    return f"{ref}#{digest}"


class RunRecord(ContractModel):
    tenant: Slug
    run_id: RunId
    source: Endpoint
    target: Endpoint
    skill_pack: PinnedPack
    started_by: Principal
    workflow_id: NonEmpty
    topology: Topology | None = None
    kind: RunKind = "migration"


class RunStatusChange(ContractModel):
    tenant: Slug
    run_id: RunId
    status: RunStatus
