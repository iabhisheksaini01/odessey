from typing import Annotated, Literal

from pydantic import Field

from urmp_contracts.access_run import AccessSummary
from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import ArtifactRef
from urmp_contracts.identity_map import IdentityLink
from urmp_contracts.ids import NonEmpty, RunId, Slug
from urmp_contracts.lanes import Lane
from urmp_contracts.mapping_proposals import DecidedMapping
from urmp_contracts.settings import Weekday

# Lanes, waves and quiet windows (doc 10, 10.2; ADR-058). Each repository gets a lane from the
# pack's lane rules and a wave after the repositories it depends on; each wave runs in its
# projects' quietest weekly window, or the profile's default when the runs are too few to show one.
Count = Annotated[int, Field(ge=0)]


class RepoLane(ContractModel):
    repository: NonEmpty
    project: NonEmpty
    target: NonEmpty
    lane: Lane
    why: NonEmpty
    wave: Annotated[int, Field(ge=1)]
    native: Count = 0
    emulated: Count = 0
    gap: Count = 0
    pending: Count = 0
    decisions: Count = 0
    disabled_source: bool = False
    depends_on: tuple[NonEmpty, ...] = ()


class WaveWindow(ContractModel):
    weekday: Weekday
    start: Annotated[str, Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")]
    hours: Annotated[int, Field(ge=1, le=24)]
    timezone: NonEmpty
    source: Literal["runs", "default"]
    runs: Count


# Wave 0 holds the org-level operations (properties, teams, invitations); a repository's own
# operations take its wave, and an operation that waits for others takes their latest wave.
class Wave(ContractModel):
    number: Count
    repositories: tuple[NonEmpty, ...] = ()
    operations: Count
    window: WaveWindow


# What the Plan Reviewer (10.3) should see, such as a default window used for lack of runs.
class PlanFinding(ContractModel):
    kind: Literal["quiet_window_unknown", "dependency_outside_plan", "runs_unreadable"]
    detail: NonEmpty


class PlanWaves(ContractModel):
    tenant: Slug
    run_id: RunId
    pack: NonEmpty
    projects: tuple[NonEmpty, ...] = ()
    identities: tuple[IdentityLink, ...] = ()
    access: AccessSummary | None = None
    mappings: tuple[DecidedMapping, ...] = ()


class WavesSummary(ContractModel):
    tenant: Slug
    run_id: RunId
    artifact: ArtifactRef
    repositories: tuple[RepoLane, ...]
    waves: tuple[Wave, ...]
    findings: tuple[PlanFinding, ...] = ()
