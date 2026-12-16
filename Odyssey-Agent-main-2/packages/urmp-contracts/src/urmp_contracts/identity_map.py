from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.canonical.identity import IdentityKind
from urmp_contracts.ids import EntityId, NonEmpty, RunId, Slug
from urmp_contracts.settings import GitHubLogin
from urmp_contracts.tools.github import AttestedLogins, OrgMembers, SamlIdentities

# Identity resolution on a non-EMU target (doc 10, 8.3; ADR-053): every source identity gets a
# defined fate and the method that decided it. The map keeps logins, roles and teams, never an
# address; a link a human or a rule decided is reused by the next run of the tenant.
Method = Literal[
    "existing_link",
    "saml",
    "attested",
    "guest",
    "no_account",
    "inactive",
    "invite",
    "agent",
    "unknown",
]
Fate = Literal["auto", "pending_invite", "needs_human_decision", "excluded"]
Proposed = Literal["link", "invite", "exclude"]
# The doc caps an agent's confidence: a human decides every ambiguous identity.
AGENT_CONFIDENCE = 0.95
Confidence = Annotated[float, Field(ge=0, le=1)]


class IdentityTarget(ContractModel):
    github_login: GitHubLogin | None = None
    org_role: Literal["owner", "member"] | None = None
    # A planned invitation; it is sent at execution (L2), never during discovery.
    invite: Literal["email", "login"] | None = None
    teams: tuple[NonEmpty, ...] = ()
    outside_collaborator: bool = False
    repos: tuple[NonEmpty, ...] = ()
    mannequin: bool = False


# A settled link is reused by the next run: a rule's email invite is looked at again, since the
# person may have accepted it, and one still waiting for a human is not settled. A human's answer
# is settled, so the next run does not ask again.
def settled(link: "IdentityLink") -> bool:
    return link.decision != "needs_human_decision" and link.method != "invite"


class IdentityLink(ContractModel):
    identity_id: EntityId
    # The display name, for the human who decides; never an address.
    name: NonEmpty | None = None
    kind: IdentityKind
    decision: Fate
    method: Method
    confidence: Confidence
    target: IdentityTarget = IdentityTarget()
    notes: tuple[NonEmpty, ...] = ()
    commits: Annotated[int, Field(gt=0)] | None = None
    # What the Identity Agent proposed for an ambiguous identity; a human accepts or excludes.
    proposed: Proposed | None = None

    @model_validator(mode="after")
    def _fate_fits(self) -> Self:
        if self.decision == "auto" and self.target.github_login is None:
            raise ValueError("an auto link names its github_login")
        if self.decision == "pending_invite" and self.target.invite is None:
            raise ValueError("a pending invite says how it invites")
        if self.target.mannequin != (self.kind is IdentityKind.NO_ACCOUNT_AUTHOR):
            raise ValueError("only a no-account author stays a mannequin")
        return self


# What the ladder reads besides the identities: the target's members, its SAML identities and
# the attested logins, each as its read tool returned it.
class TargetPeople(ContractModel):
    members: OrgMembers
    saml: SamlIdentities
    attested: AttestedLogins


class ResolveIdentities(ContractModel):
    tenant: Slug
    run_id: RunId
    pack: NonEmpty


class ResolvedIdentities(ContractModel):
    tenant: Slug
    run_id: RunId
    links: tuple[IdentityLink, ...]
    # The target's members (logins and roles), to settle a human's answer.
    members: OrgMembers
    # Steps that could not run, with why (no SSO, no attested file).
    skipped: tuple[NonEmpty, ...] = ()


AmbiguityReason = Literal["shared_login", "service_like", "service_account"]


# What the Identity Agent sees of one ambiguous identity: the minimum, never a whole address.
class IdentityFacts(ContractModel):
    identity_id: EntityId
    kind: IdentityKind
    display_name: NonEmpty
    address_local: NonEmpty | None = None
    address_domain: NonEmpty | None = None
    candidate_logins: tuple[GitHubLogin, ...] = ()
    reasons: Annotated[tuple[AmbiguityReason, ...], Field(min_length=1)]
    commit_count: Annotated[int, Field(gt=0)] | None = None


class IdentityProposal(ContractModel):
    decision: Proposed
    github_login: GitHubLogin | None = None
    confidence: Annotated[float, Field(ge=0, le=AGENT_CONFIDENCE)]
    reason: Annotated[str, Field(min_length=1, max_length=500)]

    @model_validator(mode="after")
    def _login_fits(self) -> Self:
        if (self.decision == "link") != (self.github_login is not None):
            raise ValueError("a link, and only a link, names a github_login")
        return self


class RecordIdentities(ContractModel):
    tenant: Slug
    run_id: RunId
    links: tuple[IdentityLink, ...]
