from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated

from pydantic import Field

from urmp_contracts.canonical.access import (
    AccessControlEntry,
    AccessGrant,
    BypassGrant,
    EffectiveAccess,
)
from urmp_contracts.canonical.code import (
    PolicyIR,
    PullRequestSet,
    PushPolicyIR,
    RefSet,
    RepoSettings,
    Repository,
)
from urmp_contracts.canonical.entity import CanonicalEntity
from urmp_contracts.canonical.governance import (
    AdvancedSecurity,
    AuditStream,
    Extension,
    NotificationSettings,
)
from urmp_contracts.canonical.identity import Entitlement, Group, Identity, Membership
from urmp_contracts.canonical.integrations import (
    GitHubConnection,
    PersonalAccessToken,
    ServiceHook,
)
from urmp_contracts.canonical.knowledge import Wiki, WikiPage
from urmp_contracts.canonical.project import AreaNode, Iteration, Project, Team, TeamSettings
from urmp_contracts.canonical.work_tracking import (
    Behavior,
    Board,
    DeliveryPlan,
    Picklist,
    Process,
    Query,
    Tag,
    WorkItemField,
    WorkItemRule,
    WorkItemTemplate,
    WorkItemType,
)
from urmp_contracts.errors import ConfigError

# Add a type here and to CanonicalRecord below; a unit test checks the two agree.
CANONICAL_TYPES: tuple[type[CanonicalEntity], ...] = (
    Identity,
    Group,
    Membership,
    Entitlement,
    AccessControlEntry,
    EffectiveAccess,
    AccessGrant,
    BypassGrant,
    Project,
    Team,
    TeamSettings,
    AreaNode,
    Iteration,
    Repository,
    RefSet,
    PullRequestSet,
    PolicyIR,
    PushPolicyIR,
    RepoSettings,
    Extension,
    AdvancedSecurity,
    AuditStream,
    NotificationSettings,
    PersonalAccessToken,
    ServiceHook,
    GitHubConnection,
    Wiki,
    WikiPage,
    Process,
    WorkItemType,
    Behavior,
    WorkItemField,
    Picklist,
    WorkItemRule,
    Query,
    Tag,
    WorkItemTemplate,
    Board,
    DeliveryPlan,
)

CanonicalRecord = Annotated[
    Identity
    | Group
    | Membership
    | Entitlement
    | AccessControlEntry
    | EffectiveAccess
    | AccessGrant
    | BypassGrant
    | Project
    | Team
    | TeamSettings
    | AreaNode
    | Iteration
    | Repository
    | RefSet
    | PullRequestSet
    | PolicyIR
    | PushPolicyIR
    | RepoSettings
    | Extension
    | AdvancedSecurity
    | AuditStream
    | NotificationSettings
    | PersonalAccessToken
    | ServiceHook
    | GitHubConnection
    | Wiki
    | WikiPage
    | Process
    | WorkItemType
    | Behavior
    | WorkItemField
    | Picklist
    | WorkItemRule
    | Query
    | Tag
    | WorkItemTemplate
    | Board
    | DeliveryPlan,
    Field(discriminator="entity"),
]


def entity_name(model: type[CanonicalEntity]) -> str:
    default = model.model_fields["entity"].default
    if not isinstance(default, str):
        raise ConfigError(f"{model.__name__} has no entity name")
    return default


def build_catalog(
    types: tuple[type[CanonicalEntity], ...],
) -> Mapping[str, type[CanonicalEntity]]:
    by_name: dict[str, type[CanonicalEntity]] = {}
    for model in types:
        name = entity_name(model)
        if name in by_name:
            raise ConfigError(f"entity name {name!r} is used by more than one canonical type")
        by_name[name] = model
    return MappingProxyType(by_name)


CATALOG = build_catalog(CANONICAL_TYPES)
