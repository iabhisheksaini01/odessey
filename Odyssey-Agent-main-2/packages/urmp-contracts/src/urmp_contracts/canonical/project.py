from collections.abc import Iterable
from datetime import date
from enum import StrEnum
from typing import Annotated, ClassVar, Literal, Self

from pydantic import AfterValidator, Field, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.canonical.entity import CanonicalEntity, Domain, EntityIds
from urmp_contracts.ids import EntityId, NonEmpty

ClassificationPath = Annotated[str, Field(pattern=r"^[^\\]+(?:\\[^\\]+)*$")]


class ProjectVisibility(StrEnum):
    PRIVATE = "private"
    PUBLIC = "public"


class Weekday(StrEnum):
    MONDAY = "monday"
    TUESDAY = "tuesday"
    WEDNESDAY = "wednesday"
    THURSDAY = "thursday"
    FRIDAY = "friday"
    SATURDAY = "saturday"
    SUNDAY = "sunday"


class BugBehavior(StrEnum):
    OFF = "off"
    AS_REQUIREMENTS = "as_requirements"
    AS_TASKS = "as_tasks"


def _week_order(days: Iterable[Weekday]) -> tuple[Weekday, ...]:
    order = list(Weekday)
    return tuple(sorted(set(days), key=order.index))


WorkingDays = Annotated[tuple[Weekday, ...], AfterValidator(_week_order), Field(min_length=1)]


class ProjectServices(ContractModel):
    boards: bool
    repos: bool
    pipelines: bool
    test_plans: bool
    artifacts: bool


class Project(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.PROJECT
    schema_version: ClassVar[str] = "2.0.0"
    entity: Literal["project"] = "project"
    name: NonEmpty
    visibility: ProjectVisibility
    process: NonEmpty
    # Which services are on is not in the public REST API; None until it can be read (ADR-046).
    services: ProjectServices | None = None


class Team(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.PROJECT
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["team"] = "team"
    name: NonEmpty
    project: NonEmpty
    is_default: bool = False
    admins: EntityIds = ()


class AreaAssignment(ContractModel):
    area: EntityId
    include_children: bool


class TeamSettings(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.PROJECT
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["team_settings"] = "team_settings"
    team: EntityId
    working_days: WorkingDays
    bug_behavior: BugBehavior
    backlog_iteration: EntityId | None = None
    areas: tuple[AreaAssignment, ...] = ()
    iterations: EntityIds = ()


def _root_matches_project(path: str, project: str) -> None:
    if path.split("\\", 1)[0] != project:
        raise ValueError("path must start with the project name")


class AreaNode(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.PROJECT
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["area_node"] = "area_node"
    project: NonEmpty
    path: ClassificationPath

    @model_validator(mode="after")
    def _path_is_in_project(self) -> Self:
        _root_matches_project(self.path, self.project)
        return self


class Iteration(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.PROJECT
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["iteration"] = "iteration"
    project: NonEmpty
    path: ClassificationPath
    start_date: date | None = None
    finish_date: date | None = None

    @model_validator(mode="after")
    def _dates_and_path_are_consistent(self) -> Self:
        _root_matches_project(self.path, self.project)
        if (self.start_date is None) != (self.finish_date is None):
            raise ValueError("an iteration has both start_date and finish_date, or neither")
        if self.start_date and self.finish_date and self.finish_date < self.start_date:
            raise ValueError("finish_date cannot be before start_date")
        return self
