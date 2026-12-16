from typing import Annotated, ClassVar, Literal

from pydantic import Field

from urmp_contracts.base import ContractModel
from urmp_contracts.canonical.entity import CanonicalEntity, Domain
from urmp_contracts.ids import NonEmpty

# Work tracking (doc 7, domain 8; doc 10, 12.3; ADR-069): the process a project follows, its work
# item types with their states, the fields and lists behind them, and the views people built on
# them (queries, boards, templates, plans). Work items themselves are bulk data and never a
# record (ADR-044). Like every canonical type, none holds provider free text: names and reference
# names only, no descriptions, query text kept only as WIQL.

Customization = Literal["system", "inherited", "custom"]
# ADO groups states into categories; a board and a GitHub issue's open or closed follow them.
StateCategory = Literal["Proposed", "InProgress", "Resolved", "Completed", "Removed"]
Rgb = Annotated[str, Field(pattern=r"^[0-9a-fA-F]{6}$")]


class Process(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.WORK_TRACKING
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["process"] = "process"
    name: NonEmpty
    reference_name: NonEmpty
    customization: Customization
    # The system process an inherited one derives from, by reference name.
    parent: NonEmpty | None = None
    is_default: bool = False
    enabled: bool = True


class WorkItemState(ContractModel):
    name: NonEmpty
    category: StateCategory
    color: Rgb | None = None


class WorkItemType(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.WORK_TRACKING
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["work_item_type"] = "work_item_type"
    project: NonEmpty
    name: NonEmpty
    reference_name: NonEmpty
    # standard: people plan with it; hidden: ADO keeps it internal (code review, feedback, test
    # plumbing); test: a Test Plans artifact.
    category: Literal["standard", "hidden", "test"]
    color: Rgb | None = None
    icon: NonEmpty | None = None
    disabled: bool = False
    states: tuple[WorkItemState, ...] = ()


class Behavior(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.WORK_TRACKING
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["behavior"] = "behavior"
    process: NonEmpty
    name: NonEmpty
    reference_name: NonEmpty
    rank: Annotated[int, Field(ge=0)]
    customization: Customization
    inherits: NonEmpty | None = None


class WorkItemField(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.WORK_TRACKING
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["work_item_field"] = "work_item_field"
    name: NonEmpty
    reference_name: NonEmpty
    type: NonEmpty
    picklist: bool = False
    identity: bool = False
    read_only: bool = False
    # A field a process added; System.* and Microsoft.VSTS.* fields are the platform's.
    custom: bool = False


class Picklist(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.WORK_TRACKING
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["picklist"] = "picklist"
    name: NonEmpty
    type: NonEmpty
    suggested: bool = False
    items: tuple[NonEmpty, ...] = ()


class WorkItemRule(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.WORK_TRACKING
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["work_item_rule"] = "work_item_rule"
    process: NonEmpty
    work_item_type: NonEmpty
    customization: Customization
    disabled: bool = False
    # ADO's condition and action types with the fields they name, e.g. when: State changes to
    # Done, then: make Closed Date required.
    conditions: tuple[NonEmpty, ...] = ()
    actions: tuple[NonEmpty, ...] = ()


class Query(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.WORK_TRACKING
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["query"] = "query"
    project: NonEmpty
    path: NonEmpty
    folder: bool = False
    public: bool = True
    # The query itself; GitHub Projects views are rebuilt from it.
    wiql: str | None = None


class Tag(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.WORK_TRACKING
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["tag"] = "tag"
    project: NonEmpty
    name: NonEmpty


class WorkItemTemplate(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.WORK_TRACKING
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["work_item_template"] = "work_item_template"
    project: NonEmpty
    team: NonEmpty
    name: NonEmpty
    work_item_type: NonEmpty
    # The reference names of the fields it fills, not their values.
    fields: tuple[NonEmpty, ...] = ()


class BoardColumn(ContractModel):
    name: NonEmpty
    column_type: Literal["incoming", "inProgress", "outgoing"]
    item_limit: Annotated[int, Field(ge=0)] = 0
    # Work item type to the state its cards are in while in this column.
    state_mappings: dict[NonEmpty, NonEmpty] = Field(default_factory=dict)


class Board(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.WORK_TRACKING
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["board"] = "board"
    project: NonEmpty
    team: NonEmpty
    # The backlog level it shows, e.g. Stories.
    name: NonEmpty
    columns: tuple[BoardColumn, ...] = ()
    # Swimlanes, by name; ADO's default lane has none.
    rows: tuple[NonEmpty, ...] = ()
    taskboard_columns: tuple[NonEmpty, ...] = ()


class DeliveryPlan(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.WORK_TRACKING
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["delivery_plan"] = "delivery_plan"
    project: NonEmpty
    name: NonEmpty
    type: NonEmpty
    # The team backlogs it lays out, as team name and backlog level.
    team_backlogs: tuple[NonEmpty, ...] = ()
