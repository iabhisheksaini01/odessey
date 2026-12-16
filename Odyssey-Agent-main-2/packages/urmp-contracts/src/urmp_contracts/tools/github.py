from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, BeforeValidator, Field, JsonValue, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.canonical.identity import EmailAddress
from urmp_contracts.digest import email_digest
from urmp_contracts.envelopes import ArtifactRef, ItemList
from urmp_contracts.ids import NonEmpty, Sha256Digest
from urmp_contracts.settings import (
    MAX_ALLOWED_VALUES,
    SELECT_TYPES,
    GitHubLogin,
    GitHubOrg,
    PropertyName,
    PropertyType,
    PropertyValue,
    RepositoryPermission,
)

# Inputs and outputs of the github.* read tools (doc 10, 6.1). Like the ado.* outputs, they are
# provider-shaped and carry only the fields a caller uses.


class NoArgs(ContractModel):
    pass


class OrgNameArgs(ContractModel):
    org: GitHubOrg


# installed_version is set only by GitHub Enterprise Server.
class GitHubMeta(ContractModel):
    installed_version: str | None


# plan is the plan's name ("free", "team", "enterprise"); None when the token may not see it.
class Organization(ContractModel):
    id: Annotated[int, Field(gt=0)]
    login: str
    plan: str | None


# The target org's baseline settings that 6.3 sets (doc 10, 6.3; ADR-043). The update tool takes
# the baseline it should leave; the read returns the same fields.
class OrgBaseline(ContractModel):
    org: GitHubOrg
    default_repository_permission: RepositoryPermission
    members_can_create_repositories: bool


class CustomPropertyRef(ContractModel):
    org: GitHubOrg
    property_name: PropertyName


# One org custom property as the put tool sets it and the read returns it. A put replaces the
# whole definition, so every field is stated.
class CustomProperty(ContractModel):
    org: GitHubOrg
    property_name: PropertyName
    value_type: PropertyType
    required: bool
    default_value: str | tuple[str, ...] | None
    description: str | None
    allowed_values: (
        Annotated[tuple[PropertyValue, ...], Field(max_length=MAX_ALLOWED_VALUES)] | None
    )
    values_editable_by: Literal["org_actors", "org_and_repo_actors"] | None

    @model_validator(mode="after")
    def _values_fit_the_type(self) -> Self:
        if (self.value_type in SELECT_TYPES) != (self.allowed_values is not None):
            raise ValueError("allowed_values is set exactly when value_type is a select")
        return self


# The target organization's people (doc 10, 8.3; ADR-053). GitHub returns logins, never
# addresses: a member is matched to a source identity through SAML or an attested mapping.
class OrgMember(ContractModel):
    login: str
    id: Annotated[int, Field(gt=0)]
    role: Literal["admin", "member"]


class OrgMembers(ItemList[OrgMember]):
    pass


# A SAML identity links the identity provider's name id (usually the address) to a login, once
# the person has signed in. available is false when the organization has no SAML SSO.
class SamlIdentity(ContractModel):
    name_id: str
    login: str | None


class SamlIdentities(ContractModel):
    available: bool
    items: tuple[SamlIdentity, ...] = ()


# Step 3 of identity resolution: the logins the platform lead attests for source addresses.
class AttestedLookupArgs(ContractModel):
    org: GitHubOrg
    emails: Annotated[tuple[EmailAddress, ...], Field(min_length=1, max_length=1000)]


class AttestedLogin(ContractModel):
    email: EmailAddress
    login: GitHubLogin


# available is false when no attested file is configured.
class AttestedLogins(ContractModel):
    available: bool
    items: tuple[AttestedLogin, ...] = ()


class CustomProperties(ItemList[CustomProperty]):
    pass


# What already exists in the target organization, for the snapshot (doc 10, 9.1; ADR-055). Each
# read returns the whole organization's objects of one kind, so the snapshot calls every tool
# with the organization alone.
TeamRole = Literal["maintainer", "member"]
# GitHub's repository roles, as a team's or a person's grant names them.
RepoRoleName = Literal["admin", "maintain", "write", "triage", "read"]


class TeamMember(ContractModel):
    login: str
    role: TeamRole


class TeamRepo(ContractModel):
    name: str
    role: RepoRoleName | str


class TargetTeam(ContractModel):
    slug: str
    name: str
    id: Annotated[int, Field(gt=0)]
    parent: str | None
    privacy: Literal["closed", "secret"]
    members: tuple[TeamMember, ...]
    repos: tuple[TeamRepo, ...]


class TargetTeams(ItemList[TargetTeam]):
    pass


# empty is whether the repository has any branch: GitHub's size stays 0 for minutes after the
# first push, so it cannot tell. GitHub Enterprise Importer imports only into an empty one.
class TargetRepo(ContractModel):
    name: str
    id: Annotated[int, Field(gt=0)]
    visibility: Literal["public", "private", "internal"]
    archived: bool
    default_branch: str | None
    empty: bool
    custom_properties: dict[str, JsonValue]


class TargetRepos(ItemList[TargetRepo]):
    pass


# Rule parameters stay as GitHub returns them: GitHub adds parameters over time, and the
# reconciler compares what the skill's similarity names.
class RulesetRule(ContractModel):
    type: str
    parameters: dict[str, JsonValue] | None = None


class BypassActor(ContractModel):
    actor_id: int | None
    actor_type: str
    bypass_mode: str


# repository is None for an organization ruleset.
class TargetRuleset(ContractModel):
    id: Annotated[int, Field(gt=0)]
    name: str
    repository: str | None
    source_type: Literal["Repository", "Organization", "Enterprise"]
    target: Literal["branch", "tag", "push"]
    enforcement: Literal["active", "evaluate", "disabled"]
    conditions: dict[str, JsonValue]
    rules: tuple[RulesetRule, ...]
    bypass_actors: tuple[BypassActor, ...]


class TargetRulesets(ItemList[TargetRuleset]):
    pass


# A pending invitation names a login or an address. The address is kept only as the SHA-256 of
# its lowercase form, so the reconciler can match a planned email invitation without holding it.
class OrgInvitation(ContractModel):
    id: Annotated[int, Field(gt=0)]
    login: str | None
    email_sha256: Sha256Digest | None
    role: str
    team_count: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def _names_someone(self) -> Self:
        if self.login is None and self.email_sha256 is None:
            raise ValueError("an invitation names a login or an address")
        return self


class OrgInvitations(ItemList[OrgInvitation]):
    pass


# The plan's writes (doc 10, 10.3; ADR-059). Each write's arguments are what it should leave on
# GitHub; its read-back takes the write's natural key and returns the same shape. Writes add and
# never remove what they do not name: a team keeps members it has, a repository keeps property
# values the plan does not set.
TeamSlugName = Annotated[str, Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=255)]


class TeamRef(ContractModel):
    org: GitHubOrg
    slug: TeamSlugName


# Whether a team exists, as a rollback's delete reads it back (ADR-078).
class TeamPresence(TeamRef):
    exists: bool


# A team, named by its slug, with its parent and the members the plan adds.
class TeamState(ContractModel):
    org: GitHubOrg
    slug: TeamSlugName
    privacy: Literal["closed", "secret"] = "closed"
    parent: TeamSlugName | None = None
    members: tuple[TeamMember, ...] = ()


class TeamRepoGrants(ContractModel):
    org: GitHubOrg
    slug: TeamSlugName
    repos: tuple[TeamRepo, ...]


class RepoRef(ContractModel):
    org: GitHubOrg
    repo: Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,100}$")]


class RepoProperties(ContractModel):
    org: GitHubOrg
    repo: Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,100}$")]
    properties: dict[PropertyName, str | None]


# A repository's settings the plan sets after the import (doc 10, 12.3; ADR-070): its default
# branch, and archived for a repository whose ADO source is disabled. None leaves a setting as
# it is.
class RepoSettings(ContractModel):
    org: GitHubOrg
    repo: Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,100}$")]
    default_branch: Annotated[str, Field(min_length=1, max_length=255)] | None = None
    archived: bool | None = None


class RepoState(ContractModel):
    org: GitHubOrg
    repo: Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,100}$")]
    exists: bool
    empty: bool | None = None


# scope is "org" for an organization ruleset, else the repository's name.
class RulesetRef(ContractModel):
    org: GitHubOrg
    scope: NonEmpty
    name: NonEmpty


class RulesetState(ContractModel):
    org: GitHubOrg
    scope: NonEmpty
    name: NonEmpty
    target: Literal["branch", "tag", "push"]
    enforcement: Literal["active", "evaluate", "disabled"]
    conditions: dict[str, JsonValue] = Field(default_factory=dict)
    rules: tuple[RulesetRule, ...] = ()
    bypass_teams: tuple[TeamSlugName, ...] = ()
    # The bypass teams that may bypass only when they merge a pull request, not when they push
    # (doc 10, 12.3 L5; ADR-072); the others bypass always.
    pull_request_bypass: tuple[TeamSlugName, ...] = ()


# Whether a ruleset exists, for a delete's read-back: gone is done.
class RulesetPresence(ContractModel):
    org: GitHubOrg
    scope: NonEmpty
    name: NonEmpty
    exists: bool


# An invitation to send: a login, or an address. The address is used only to send; every output
# names the invitee by the address's hash.
class InviteRequest(ContractModel):
    org: GitHubOrg
    login: GitHubLogin | None = None
    email: EmailAddress | None = None
    role: Literal["direct_member", "admin"] = "direct_member"
    # The teams GitHub adds the person to on acceptance, by slug (doc 10, 12.3; ADR-069).
    teams: tuple[TeamSlugName, ...] = ()

    @model_validator(mode="after")
    def _one_invitee(self) -> Self:
        if (self.login is None) == (self.email is None):
            raise ValueError("an invitation names a login or an address, not both")
        return self

    # How every output names the person: the login, or the address's hash.
    @property
    def invitee(self) -> str:
        return self.login if self.login is not None else email_digest(str(self.email))


# invitee is the login, or the SHA-256 of the lowercase address.
class InvitationRef(ContractModel):
    org: GitHubOrg
    invitee: NonEmpty


class InvitationState(ContractModel):
    org: GitHubOrg
    invitee: NonEmpty
    role: Literal["direct_member", "admin"] = "direct_member"
    pending: bool = True


# Whether an invitation is still pending, as a rollback's cancel reads it back (ADR-078).
class InvitationPending(InvitationRef):
    pending: bool


# An import by GitHub Enterprise Importer: the new repository and the ADO repository it comes
# from. Its dry run is the preflight (ADR-059); the import itself is a bulk job (Phase 12). The
# source facts come from discovery, read through the gateway under the source's scope, so this
# GitHub tool never reads ADO itself.
# A GitHub Enterprise Importer migration of one ADO repository (doc 10, 12.3; ADR-070): the
# source by organization, project and name, as GEI's source URL names it.
class RepoImport(ContractModel):
    org: GitHubOrg
    repo: Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,100}$")]
    source_org: NonEmpty
    source_project: NonEmpty
    source_repository: NonEmpty
    source_disabled: bool = False
    source_size_bytes: Annotated[int, Field(ge=0)] = 0
    visibility: Literal["private", "internal", "public"] = "private"


# Git LFS objects of an imported repository (doc 10, 12.3; ADR-070): GEI does not move them, so a
# job pushes them from the ADO repository to the GitHub one and checks GitHub serves each.
class LfsPush(ContractModel):
    org: GitHubOrg
    repo: Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,100}$")]
    source_org: NonEmpty
    source_project: NonEmpty
    source_repository: NonEmpty


class LfsPushed(ContractModel):
    org: GitHubOrg
    repo: Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,100}$")]
    objects: Annotated[int, Field(ge=0)]
    bytes: Annotated[int, Field(ge=0)]


class LfsPushes(ItemList[LfsPushed]):
    pass


# A repository for an ADO source that is not imported (doc 10, 12.3; ADR-070): created with a
# README that names the ADO repository, then archived.
class PlaceholderRepo(ContractModel):
    org: GitHubOrg
    repo: Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,100}$")]
    source_org: NonEmpty
    source_project: NonEmpty
    source_repository: NonEmpty
    visibility: Literal["private", "internal", "public"] = "private"


# What a finished import left: GEI's migration id, its warnings and the copy of its log, which
# GitHub keeps for one day after the migration ends.
class GeiMigration(ContractModel):
    org: GitHubOrg
    repo: Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,100}$")]
    migration_id: NonEmpty
    state: Literal["SUCCEEDED"]
    warnings_count: Annotated[int, Field(ge=0)] = 0
    log: ArtifactRef | None = None


class GeiMigrations(ItemList[GeiMigration]):
    pass


# Organization issue types (doc 10, 12.3; ADR-069), named by their name, which is unique in an
# organization. GitHub's colors are a fixed set; the description is not set by the platform.
IssueTypeColor = Literal["gray", "blue", "green", "yellow", "orange", "red", "pink", "purple"]
IssueTypeName = Annotated[str, Field(min_length=1, max_length=255)]


class IssueTypeRef(ContractModel):
    org: GitHubOrg
    name: IssueTypeName


class IssueTypeState(ContractModel):
    org: GitHubOrg
    name: IssueTypeName
    color: IssueTypeColor | None = None
    is_enabled: bool = True


class TargetIssueType(ContractModel):
    id: int | None
    name: IssueTypeName
    color: IssueTypeColor | None = None
    is_enabled: bool = True


class TargetIssueTypes(ItemList[TargetIssueType]):
    pass


# A person's direct access to a repository (doc 10, 12.3 L4; ADR-071), with GitHub's permission
# names; pending: invited, not yet accepted.
CollaboratorPermission = Literal["pull", "triage", "push", "maintain", "admin"]
RepoName = Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,100}$")]


class CollaboratorRef(ContractModel):
    org: GitHubOrg
    repo: RepoName
    login: GitHubLogin


class CollaboratorGrant(ContractModel):
    org: GitHubOrg
    repo: RepoName
    login: GitHubLogin
    permission: CollaboratorPermission


class CollaboratorState(ContractModel):
    org: GitHubOrg
    repo: RepoName
    login: GitHubLogin
    permission: CollaboratorPermission | None = None
    pending: bool = False


class TargetCollaborator(ContractModel):
    repository: RepoName
    login: GitHubLogin
    permission: CollaboratorPermission
    pending: bool = False


class TargetCollaborators(ItemList[TargetCollaborator]):
    pass


# A repository's .github/CODEOWNERS (ADR-071): its lines as written, the first one a comment the
# platform writes as its mark.
CodeownersLine = Annotated[str, Field(min_length=1, max_length=2000)]


class CodeownersFile(ContractModel):
    org: GitHubOrg
    repo: RepoName
    lines: Annotated[tuple[CodeownersLine, ...], Field(min_length=1)]


class CodeownersState(ContractModel):
    org: GitHubOrg
    repo: RepoName
    exists: bool
    lines: tuple[CodeownersLine, ...] = ()


class TargetCodeowners(ContractModel):
    repository: RepoName
    header: str
    lines: tuple[CodeownersLine, ...]


class TargetCodeownersList(ItemList[TargetCodeowners]):
    pass


# A person's mannequin, claimed for them (doc 10, 12.3 L6; ADR-074). GEI makes a mannequin for
# each person of the source it cannot place; the person is named by the hash of their address,
# which GitHub keeps as the mannequin's source email, so no address is in the plan.
class MannequinClaim(ContractModel):
    org: GitHubOrg
    email_sha256: Sha256Digest
    login: GitHubLogin


class MannequinClaimed(ContractModel):
    org: GitHubOrg
    email_sha256: Sha256Digest
    login: GitHubLogin
    # The mannequin's login; None when GEI made none for this person (nothing to claim).
    mannequin: NonEmpty | None = None
    invited: bool = False


class MannequinClaims(ItemList[MannequinClaimed]):
    pass


# GitHub webhooks that replace ADO web hook subscriptions (doc 10, 12.3 L9; ADR-076). The
# receiver URL's path and query can carry a token, so only its host is read back; the webhook's
# secret is never read, and the state names where the platform stored it.
WebhookEvent = Annotated[str, Field(pattern=r"^[a-z_]{1,64}$")]


def _events(value: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(sorted(set(value)))


WebhookEvents = Annotated[tuple[WebhookEvent, ...], Field(min_length=1), AfterValidator(_events)]


class TargetWebhook(ContractModel):
    # None for an organization webhook.
    repository: RepoName | None
    id: int
    events: tuple[str, ...]
    active: bool
    target_host: str | None


class TargetWebhooks(ItemList[TargetWebhook]):
    pass


def _org_level(value: object) -> object:
    return value or None


class WebhookRef(ContractModel):
    org: GitHubOrg
    # None (or "" in a natural key) for an organization webhook.
    repo: Annotated[RepoName | None, BeforeValidator(_org_level)] = None
    source_subscription: UUID


class WebhookSpec(WebhookRef):
    events: WebhookEvents
    active: bool = False


class WebhookState(ContractModel):
    org: GitHubOrg
    repo: RepoName | None = None
    source_subscription: UUID
    id: int | None = None
    events: tuple[str, ...] = ()
    active: bool | None = None
    target_host: str | None = None
    # The secret ref of the webhook's secret, e.g. secret://aws-sm/...; never the value.
    secret: str | None = None
