import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from urmp_contracts.canonical.access import AccessControlEntry
from urmp_contracts.canonical.identity import Identity, IdentityKind
from urmp_contracts.identity_map import (
    AmbiguityReason,
    Fate,
    IdentityFacts,
    IdentityLink,
    IdentityProposal,
    IdentityTarget,
    Method,
    TargetPeople,
)
from urmp_contracts.tools.github import OrgMembers

# The resolution ladder (doc 10, 8.3; ADR-053). Pure: the same identities and target reads give
# the same links. The first step that decides wins and is recorded as the method. An identity
# no rule can place safely is returned for the Identity Agent and a human.
# A shared mailbox or an automation account: no person to invite.
SERVICE_LIKE = re.compile(
    r"(^|[._+-])(no-?reply|bot|build|service|svc|automation|support|team|shared|admin)([._+-]|$)",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class Ambiguous:
    identity: Identity
    reasons: tuple[AmbiguityReason, ...]
    candidates: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Resolution:
    links: tuple[IdentityLink, ...]
    ambiguous: tuple[Ambiguous, ...]


def address(identity: Identity) -> str | None:
    for value in (identity.email, identity.principal_name):
        if value and "@" in value:
            return value.lower()
    return None


def _service_like(identity: Identity) -> bool:
    local = (address(identity) or "").partition("@")[0]
    return bool(SERVICE_LIKE.search(local)) or bool(SERVICE_LIKE.search(identity.display_name))


def _logins(people: TargetPeople) -> dict[str, tuple[str, Method]]:
    found: dict[str, tuple[str, Method]] = {}
    for item in people.attested.items:
        found[item.email.lower()] = (item.login, "attested")
    # SAML is the identity provider's own word, so it wins over an attestation.
    for saml in people.saml.items:
        if saml.login is not None:
            found[saml.name_id.lower()] = (saml.login, "saml")
    return found


def _linked(
    identity: Identity, login: str, method: Method, people: TargetPeople, repos: tuple[str, ...]
) -> IdentityLink:
    roles = {m.login.lower(): m.role for m in people.members.items}
    role = roles.get(login.lower())
    confidence = 1.0 if method == "saml" else 0.99
    kind = identity.kind
    if kind is IdentityKind.GUEST:
        target = IdentityTarget(github_login=login, outside_collaborator=True, repos=repos)
        return IdentityLink(identity_id=identity.id, name=identity.display_name, kind=kind,
                            decision="needs_human_decision",
                            method="guest", confidence=confidence, target=target,
                            notes=(GUEST_NOTE,))  # fmt: skip
    mannequin = kind is IdentityKind.NO_ACCOUNT_AUTHOR
    if role is None:
        target = IdentityTarget(github_login=login, invite="login", mannequin=mannequin)
        return IdentityLink(identity_id=identity.id, name=identity.display_name, kind=kind,
                            decision="pending_invite",
                            method=method, confidence=confidence, target=target,
                            commits=identity.commit_count)  # fmt: skip
    target = IdentityTarget(
        github_login=login, org_role="owner" if role == "admin" else "member", mannequin=mannequin
    )
    return IdentityLink(identity_id=identity.id, name=identity.display_name, kind=kind,
                        decision="auto", method=method,
                        confidence=confidence, target=target,
                        commits=identity.commit_count)  # fmt: skip


GUEST_NOTE = (
    "ADO B2B guest -> GitHub outside collaborator (non-EMU) / EMU guest collaborator (enterprise)"
)


def _link(identity: Identity, decision: Fate, method: Method, **fields: Any) -> IdentityLink:
    return IdentityLink.model_validate(
        {"identity_id": identity.id, "name": identity.display_name, "kind": identity.kind,
         "decision": decision, "method": method, "confidence": 1.0, **fields}
    )  # fmt: skip


def _unlinked(identity: Identity, repos: tuple[str, ...]) -> IdentityLink:
    kind = identity.kind
    if kind is IdentityKind.GUEST:
        target = IdentityTarget(outside_collaborator=True, repos=repos)
        return _link(identity, "needs_human_decision", "guest", target=target,
                     notes=(GUEST_NOTE,))  # fmt: skip
    if kind is IdentityKind.NO_ACCOUNT_AUTHOR:
        return _link(identity, "excluded", "no_account", target=IdentityTarget(mannequin=True),
                     commits=identity.commit_count,
                     notes=("stays a mannequin; listed on the receipt",))  # fmt: skip
    if kind is IdentityKind.INACTIVE:
        return _link(identity, "excluded", "inactive")
    found = address(identity) is not None
    if kind is IdentityKind.MEMBER and found:
        return _link(identity, "pending_invite", "invite", target=IdentityTarget(invite="email"),
                     notes=("linked when the invitation is accepted",))  # fmt: skip
    if kind is IdentityKind.UNKNOWN:
        why = "the source does not say member or guest: a human decides"
    else:
        why = f"{kind} identity with no address: a human decides"
    return _link(identity, "needs_human_decision", "unknown", notes=(why,))


def resolve(
    identities: Sequence[Identity],
    previous: Mapping[str, IdentityLink],
    people: TargetPeople,
    repos: Mapping[str, tuple[str, ...]],
) -> Resolution:
    logins = _logins(people)
    claimed = Counter(
        logins[a][0].lower() for i in identities if (a := address(i)) is not None and a in logins
    )
    links: list[IdentityLink] = []
    ambiguous: list[Ambiguous] = []
    for identity in sorted(identities, key=lambda i: i.id):
        held = previous.get(identity.id)
        if held is not None:
            links.append(held.model_copy(update={"method": "existing_link", "confidence": 1.0}))
            continue
        found = logins.get(address(identity) or "")
        reasons: list[AmbiguityReason] = []
        if found is not None and claimed[found[0].lower()] > 1:
            reasons.append("shared_login")
        if identity.kind is IdentityKind.SERVICE_ACCOUNT:
            reasons.append("service_account")
        elif identity.kind is IdentityKind.MEMBER and _service_like(identity):
            reasons.append("service_like")
        if reasons:
            candidates = (found[0],) if found is not None else ()
            ambiguous.append(Ambiguous(identity, tuple(reasons), candidates))
        elif found is not None:
            links.append(_linked(identity, *found, people, repos.get(identity.id, ())))
        else:
            links.append(_unlinked(identity, repos.get(identity.id, ())))
    return Resolution(tuple(links), tuple(ambiguous))


# The Identity Agent's view of one ambiguous identity: the address split, never whole.
def facts_of(item: Ambiguous) -> IdentityFacts:
    found = address(item.identity)
    local, _, domain = found.partition("@") if found else ("", "", "")
    return IdentityFacts(
        identity_id=item.identity.id,
        kind=item.identity.kind,
        display_name=item.identity.display_name,
        address_local=local or None,
        address_domain=domain or None,
        candidate_logins=item.candidates,
        reasons=item.reasons,
        commit_count=item.identity.commit_count,
    )


# An ambiguous identity waits for a human with the agent's proposal, or with none when the
# agent could not answer.
def proposed_link(item: Ambiguous, proposal: IdentityProposal | None) -> IdentityLink:
    identity = item.identity
    reasons = ", ".join(item.reasons)
    if proposal is None:
        note = f"ambiguous ({reasons}); the Identity Agent proposed nothing"
        return _link(identity, "needs_human_decision", "agent", confidence=0.0, notes=(note,))
    target = IdentityTarget(
        github_login=proposal.github_login,
        mannequin=identity.kind is IdentityKind.NO_ACCOUNT_AUTHOR,
    )
    return _link(identity, "needs_human_decision", "agent", confidence=proposal.confidence,
                 target=target, proposed=proposal.decision, commits=identity.commit_count,
                 notes=(f"ambiguous ({reasons})", proposal.reason))  # fmt: skip


# A human's answer settles a link that waited (doc 10, 8.3). Accepting the agent's proposal
# follows it; the target's members decide whether a login is linked now or invited.
def decided_link(link: IdentityLink, choice: str, members: OrgMembers) -> IdentityLink:
    if choice == EXCLUDE:
        return link.model_copy(update={"decision": "excluded"})
    target = link.target
    login = target.github_login
    roles = {m.login.lower(): m.role for m in members.items}
    plan = link.proposed if choice == ACCEPT else "invite"
    if plan == "exclude":
        return link.model_copy(update={"decision": "excluded"})
    if plan == "link" and login is not None and login.lower() in roles:
        role = "owner" if roles[login.lower()] == "admin" else "member"
        new_target = target.model_copy(update={"org_role": role, "invite": None})
        return link.model_copy(update={"decision": "auto", "target": new_target})
    invite: Literal["email", "login"] = "login" if login is not None else "email"
    new_target = target.model_copy(update={"invite": invite})
    return link.model_copy(update={"decision": "pending_invite", "target": new_target})


ACCEPT = "accept"
EXCLUDE = "exclude"
INVITE = "invite"
OUTSIDE_COLLABORATOR = "outside_collaborator"


# The choices a waiting link offers, and its default: a guest keeps its access as an outside
# collaborator, an unknown kind is invited, an agent's proposal is accepted.
def choices(link: IdentityLink) -> tuple[tuple[str, ...], str]:
    if link.method == "guest":
        return (OUTSIDE_COLLABORATOR, EXCLUDE), OUTSIDE_COLLABORATOR
    if link.method == "agent" and link.proposed is not None:
        return (ACCEPT, EXCLUDE), ACCEPT
    if link.method == "agent":
        return (INVITE, EXCLUDE), EXCLUDE
    return (INVITE, EXCLUDE), INVITE


# The repositories each identity holds a direct entry on: a guest is offered as an outside
# collaborator on exactly these.
def repos_of(entries: Sequence[AccessControlEntry]) -> dict[str, tuple[str, ...]]:
    found: dict[str, set[str]] = {}
    for entry in entries:
        repository = entry.resource.repository
        if entry.subject.kind == "identity" and repository is not None and entry.allow:
            found.setdefault(entry.subject.id, set()).add(repository)
    return {identity: tuple(sorted(repos)) for identity, repos in found.items()}
