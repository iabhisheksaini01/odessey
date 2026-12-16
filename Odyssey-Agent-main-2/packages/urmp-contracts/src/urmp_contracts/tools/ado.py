import re
from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, Field, JsonValue

from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import ItemList, UntrustedText
from urmp_contracts.ids import NonEmpty

# Inputs and outputs of the ado.* read tools (doc 10, 2.10 and Appendix A; ADR-020). Outputs
# are source-shaped: they keep ADO's meaning and leave normalization to the mapping rules.

_GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


# Scope deny rules match project and repository names, and ADO accepts an id wherever it
# accepts a name, so an id would get past a rule written for the name.
def _name_not_id(value: str) -> str:
    if _GUID.match(value):
        raise ValueError("use the name, not an id")
    return value


AdoName = Annotated[
    str, Field(min_length=1, max_length=256, pattern=r"^[^/]+$"), AfterValidator(_name_not_id)
]


class OrgArgs(ContractModel):
    pass


class ProjectArgs(ContractModel):
    project: AdoName


class RepositoryArgs(ContractModel):
    project: AdoName
    repository: AdoName


class PolicyTypeArgs(ContractModel):
    project: AdoName
    type_id: UUID


class ConnectionData(ContractModel):
    instance_id: UUID
    deployment_id: UUID
    deployment_type: str
    authenticated_user_id: UUID


# Where the org lives (doc 10, 6.1). ADO publishes no region field: the region is read from the
# org's scale unit, the first label of its host-GUID access point (tfsprodcin2). The tenant is
# the Entra tenant in the connecting identity's descriptor; None for an identity without one.
class OrgRegion(ContractModel):
    deployment_type: str
    scale_unit: str | None
    tenant_id: UUID | None


# One PAT scope area and what a cheap probe of it answered (doc 10, 6.1). ADO answers 401 or
# 403 when the token lacks the scope; any other answer, a 404 included, proves the scope. None
# when the probe could not run (a project-level probe in an organization with no readable
# project).
class TokenScopeArea(ContractModel):
    area: NonEmpty
    scope: NonEmpty
    tools: tuple[NonEmpty, ...]
    status: int | None
    granted: bool | None


class TokenScopes(ContractModel):
    areas: tuple[TokenScopeArea, ...]


class Project(ContractModel):
    id: UUID
    name: str
    description: UntrustedText | None
    state: str
    visibility: str
    revision: int
    last_update_time: AwareDatetime


class Projects(ItemList[Project]):
    pass


# One project with its capabilities: the process it was created from and its version control
# (doc 10, 7.2; ADR-046), and its default team.
class ProjectDetails(ContractModel):
    id: UUID
    name: str
    description: UntrustedText | None
    state: str
    visibility: str
    revision: int
    last_update_time: AwareDatetime
    process_template: str
    process_template_id: UUID
    source_control: str
    default_team_id: UUID | None
    default_team_name: str | None


class Team(ContractModel):
    id: UUID
    name: str
    description: UntrustedText | None
    project_id: UUID
    project_name: str


class Teams(ItemList[Team]):
    pass


# One admin of one team (doc 10, 12.3; ADR-069), named as its own record is: a user by its
# identity provider and origin id, a group by its project and origin id. key is team and
# identity, unique across the project, for the extractor's lookup table.
class TeamAdmin(ContractModel):
    team: UUID
    id: str
    key: str
    kind: Literal["identity", "group", "other"]
    scope: str
    source_id: str


class TeamAdmins(ItemList[TeamAdmin]):
    pass


# One work item type of a project (doc 10, 12.3; ADR-069), with its states. category comes from
# ADO's type categories: hidden for its internal types, test for Test Plans' artifacts. No
# description: it is free text and nothing downstream needs it.
class WorkItemTypeState(ContractModel):
    name: str
    category: str
    color: str | None = None


class WorkItemTypeInfo(ContractModel):
    name: str
    reference_name: str
    category: Literal["standard", "hidden", "test"]
    color: str | None = None
    icon: str | None = None
    disabled: bool = False
    states: tuple[WorkItemTypeState, ...] = ()


class WorkItemTypes(ItemList[WorkItemTypeInfo]):
    pass


class Repository(ContractModel):
    id: UUID
    name: str
    project_id: UUID
    project_name: str
    default_branch: str | None
    size: Annotated[int, Field(ge=0)]
    is_disabled: bool
    is_in_maintenance: bool
    remote_url: str
    ssh_url: str
    web_url: str


class Repositories(ItemList[Repository]):
    pass


# Whether an ADO repository is disabled (doc 10, 12.3; ADR-070): the one source write a plan may
# hold, to enable a disabled repository for its import and disable it again after.
class SourceRepoState(ContractModel):
    project: NonEmpty
    repository: NonEmpty
    disabled: bool


# Whether a repository keeps files in Git LFS (doc 10, 12.3; ADR-070), from its root
# .gitattributes on the default branch. None: ADO cannot read it (a disabled repository).
class LfsUsage(ContractModel):
    repository_id: UUID
    uses_lfs: bool | None


class LfsUsages(ItemList[LfsUsage]):
    pass


class Ref(ContractModel):
    name: str
    object_id: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
    peeled_object_id: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")] | None
    creator_id: UUID | None
    is_locked: bool


class Refs(ItemList[Ref]):
    pass


# settings is kept as ADO returns it, because each policy type has its own settings; the
# mapping rules read it. A free-text "message" inside it is wrapped as untrusted text.
class PolicyConfiguration(ContractModel):
    id: Annotated[int, Field(gt=0)]
    revision: int
    type_id: UUID
    type_name: str
    is_enabled: bool
    is_blocking: bool
    is_deleted: bool
    is_enterprise_managed: bool
    created_by_id: UUID | None
    created_date: AwareDatetime
    settings: dict[str, JsonValue]


class PolicyConfigurations(ItemList[PolicyConfiguration]):
    pass


# A reviewer a project's policies name, resolved to the record its own skill extracts (ADR-047):
# a user by its identity provider (scope) and origin id, a group by its project id and origin id.
# Nothing personal is kept: the identity read carries mail and account names, which stay there.
class PolicyReviewer(ContractModel):
    id: UUID
    kind: Literal["identity", "group", "other"]
    scope: str
    source_id: str


class PolicyReviewers(ItemList[PolicyReviewer]):
    pass


# One access control entry of the Git repositories namespace (ADR-048), at the token it is set
# on: the project, a repository, or a branch (ref decoded from ADO's hex token). allow and deny
# hold the namespace's action names. subject_key stands for the descriptor, which can hold a
# person's UPN; ado.security.list_git_acl_subjects resolves it.
class GitAce(ContractModel):
    ace_id: str
    token: str
    level: Literal["project", "repository", "branch"]
    project_id: UUID
    project_name: str
    repository_id: UUID | None
    ref: str | None
    subject_key: str
    # ADO keeps a deleted repository's ACL (it may be restored from the recycle bin); its
    # entries name a repository the project no longer lists.
    deleted_repository: bool
    inherit_permissions: bool
    allow: dict[str, bool]
    deny: dict[str, bool]


class GitAces(ItemList[GitAce]):
    pass


class AclSubject(ContractModel):
    subject_key: str
    kind: Literal["identity", "group", "other"]
    scope: str
    source_id: str


class AclSubjects(ItemList[AclSubject]):
    pass


# One personal access token, as the token admin API lists a user's tokens (ADR-049). The owner
# is the Graph user whose tokens were read, as identity.user builds its id. The token and its
# alternate are secrets: the API returns them empty, and they are never read either way.
# target_accounts is empty when the token reaches every organization its owner can.
class SessionToken(ContractModel):
    authorization_id: str
    display_name: str
    scopes: tuple[str, ...]
    target_accounts: tuple[str, ...]
    valid: bool
    valid_to: date
    owner_kind: Literal["identity"]
    owner_scope: str
    owner_source_id: str


class SessionTokens(ItemList[SessionToken]):
    pass


# One service hook subscription (doc 10, 7.4 and 12.3 L9; ADR-076). The consumer's URL stays in
# ADO: its path and query can carry a token, so only its scheme and host are read here. The
# gateway reads the whole URL by subscription id when it creates the GitHub webhook. Who made or
# changed the subscription is left out.
class HookSubscription(ContractModel):
    id: UUID
    publisher_id: str
    event_type: str
    consumer_id: str
    consumer_action_id: str
    status: str
    project_id: UUID | None
    project_name: str | None
    repository_id: str | None
    # None for a repository filter whose repository no longer exists.
    repository_name: str | None
    branch: str | None
    # The names of the other publisher filters that are set, never their values.
    other_filters: tuple[str, ...]
    consumer_inputs: tuple[str, ...]
    target_scheme: str | None
    target_host: str | None


class HookSubscriptions(ItemList[HookSubscription]):
    pass


class PolicyType(ContractModel):
    id: UUID
    display_name: str
    description: str


# type is ADO's own word (projectWiki, codeWiki), kept as returned; the mapping rules decide what
# it means, so a new wiki type reaches them instead of failing here.
class Wiki(ContractModel):
    id: UUID
    name: str
    type: str
    project_id: UUID
    repository_id: UUID
    mapped_path: str | None


class Wikis(ItemList[Wiki]):
    pass


# One page of a wiki (ADR-077): its path, its place among its siblings and the file that holds
# it. Never its text: the page tree is read without content.
class WikiPageEntry(ContractModel):
    wiki_id: UUID
    wiki_name: str
    path: str
    order: Annotated[int, Field(ge=0)]
    # None for a code wiki's folder page, which has sub-pages but no file of its own.
    git_item_path: str | None
    is_parent_page: bool


class WikiPages(ItemList[WikiPageEntry]):
    pass


# Topology evidence (doc 10, 6.2). A Graph descriptor is <subject type>.<id>; the gateway reads
# the subject type into a kind, so callers need no ADO knowledge to tell people from groups.
Descriptor = Annotated[str, Field(pattern=r"^[a-z0-9]+\.[A-Za-z0-9+/=_-]+$", max_length=1024)]
SubjectKind = Literal["user", "group", "service", "other"]


class Member(ContractModel):
    descriptor: Descriptor
    kind: SubjectKind


# One group of a project with its direct members. principal_name is [project]\group.
class GroupMembers(ContractModel):
    descriptor: Descriptor
    principal_name: str
    members: tuple[Member, ...]


class ProjectMemberships(ItemList[GroupMembers]):
    pass


# One group in a project's scope (ADR-046). origin is vsts for a group ADO holds, aad for an
# Entra group added to the project. Team groups are listed too.
class GraphGroup(ContractModel):
    descriptor: Descriptor
    display_name: str
    principal_name: str
    description: UntrustedText | None
    origin: str
    origin_id: str
    project_id: UUID
    project_name: str


class GraphGroups(ItemList[GraphGroup]):
    pass


# One user of the organization (ADR-046). meta_type is member or guest when the directory says;
# Graph leaves it out for some users, and then it is unknown, never guessed.
class GraphUser(ContractModel):
    descriptor: Descriptor
    display_name: str
    principal_name: str
    mail_address: str | None
    origin: str
    origin_id: str
    meta_type: str | None


class GraphUsers(ItemList[GraphUser]):
    pass


# One extension installed in the organization (ADR-047). flags and install_flags are ADO's
# flag lists, split from its comma-separated text ("builtIn, trusted"); scopes are the OAuth
# scopes the organization granted it.
class InstalledExtension(ContractModel):
    publisher_id: str
    publisher_name: str
    extension_id: str
    extension_name: str
    version: str
    flags: tuple[str, ...]
    install_flags: tuple[str, ...]
    scopes: tuple[str, ...]


class InstalledExtensions(ItemList[InstalledExtension]):
    pass


# One resources.repositories entry of a pipeline's YAML, as the YAML states it: name is
# project/repo or repo for type git, owner/repo for GitHub. project and repository are set for an
# Azure Repos repository of the pipeline's own org.
class RepositoryResource(ContractModel):
    alias: str
    type: str
    name: str
    ref: str | None
    endpoint: str | None
    project: str | None
    repository: str | None


# problem says, in the gateway's words, why the YAML's resources could not be read; the
# pipeline is still listed.
class PipelineResources(ContractModel):
    id: Annotated[int, Field(gt=0)]
    name: str
    folder: str
    queue_status: str
    repository: str | None
    repository_type: str | None
    yaml_path: str | None
    repositories: tuple[RepositoryResource, ...]
    problem: str | None


class PipelinesResources(ItemList[PipelineResources]):
    pass


# A build pipeline by id and name, without its process or YAML (ADR-047): what a policy that
# names a pipeline needs. queue_status is enabled, paused or disabled.
class BuildDefinition(ContractModel):
    id: Annotated[int, Field(gt=0)]
    name: str
    folder: str
    queue_status: str


class BuildDefinitions(ItemList[BuildDefinition]):
    pass


# A .gitmodules entry. organization, project and repository are set when the url names an
# Azure Repos repository; the url never carries credentials.
class Submodule(ContractModel):
    name: str
    path: str
    url: str
    organization: str | None
    project: str | None
    repository: str | None


class Submodules(ItemList[Submodule]):
    pass


class WorkItemCount(ContractModel):
    count: Annotated[int, Field(ge=0)]


# One commit author of a project's repositories (identity.commit-author; ADR-053): default
# branches only, newest name, commit count. account says whether a Graph user of the
# organization has this address, so the skill keeps only authors with no account.
class CommitAuthor(ContractModel):
    # A hash of the lowercased address: the record's id, so no address is in an id.
    key: Annotated[str, Field(pattern=r"^[0-9a-f]{24}$")]
    email: str
    name: str
    commits: Annotated[int, Field(gt=0)]
    repositories: tuple[str, ...]
    account: bool


class CommitAuthors(ItemList[CommitAuthor]):
    pass


# One direct member of one group (identity.membership; ADR-054): the group as identity.group
# names it (project id, or org for an organization group) and the member as the user or group
# record its own skill extracts. Service identities are not listed: no record names them. key
# identifies the pair.
class GroupMembership(ContractModel):
    key: Annotated[str, Field(pattern=r"^[0-9a-f]{24}$")]
    group_kind: Literal["group"] = "group"
    group_scope: str
    group_source_id: str
    member_kind: Literal["identity", "group"]
    member_scope: str
    member_source_id: str


class GroupMemberships(ItemList[GroupMembership]):
    pass


# One explicit entry on the Git namespace's root token, which applies to every repository of
# the organization (access.org-acl; ADR-054). Project Collection Administrators hold their
# access here. The subject is the user or group record its own skill extracts.
class OrgGitAce(ContractModel):
    ace_id: Annotated[str, Field(pattern=r"^[0-9a-f]{24}$")]
    subject_kind: Literal["identity", "group"]
    subject_scope: str
    subject_source_id: str
    allow: dict[str, bool]
    deny: dict[str, bool]


class OrgGitAces(ItemList[OrgGitAce]):
    pass


# Pipeline runs per weekday (0 is Monday) and hour, in UTC, for the plan's quiet windows (doc
# 10, 10.2; ADR-058). A run counts at its start, or its completion when it has no start.
class PipelineRunsArgs(ContractModel):
    project: AdoName
    since: date


class RunHour(ContractModel):
    weekday: Annotated[int, Field(ge=0, le=6)]
    hour: Annotated[int, Field(ge=0, le=23)]
    runs: Annotated[int, Field(gt=0)]


class PipelineRunHours(ContractModel):
    project: AdoName
    since: date
    runs: Annotated[int, Field(ge=0)]
    hours: tuple[RunHour, ...] = ()
