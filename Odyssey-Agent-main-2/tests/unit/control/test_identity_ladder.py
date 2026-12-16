from typing import Any

import pytest
from pydantic import ValidationError
from urmp_contracts.canonical.identity import Identity
from urmp_contracts.identity_map import IdentityLink, IdentityProposal, IdentityTarget, TargetPeople
from urmp_contracts.tools.github import (
    AttestedLogin,
    AttestedLogins,
    OrgMember,
    OrgMembers,
    SamlIdentities,
    SamlIdentity,
)
from urmp_control.engines.identity import (
    Ambiguous,
    choices,
    decided_link,
    facts_of,
    proposed_link,
    repos_of,
    resolve,
)

pytestmark = pytest.mark.unit

# The resolution ladder (doc 10, 8.3; ADR-053) on the doc's identities, by role.
SOURCE = {"provider": "azure-devops", "ref": "r", "skill": "azure-devops/identity.user@0.1.0"}


def identity(name: str, kind: str = "member", **fields: Any) -> Identity:
    base: dict[str, Any] = {
        "id": f"ent:contoso-poc:azure-devops:aad:identity:{name}",
        "source": SOURCE,
        "kind": kind,
        "display_name": name,
        "email": f"{name}@example.invalid",
        "principal_name": f"{name}@example.invalid",
    }
    if kind == "no_account_author":
        base.pop("principal_name")
    return Identity.model_validate({**base, **fields})


OWNER = identity("org-owner")
LEAD = identity("payments-lead")
GUEST = identity("contractor", "guest")
AUTHOR = identity("rahul", "no_account_author", commit_count=17)


def people(
    attested: dict[str, str] | None = None,
    saml: dict[str, str] | None = None,
    members: dict[str, str] | None = None,
) -> TargetPeople:
    return TargetPeople(
        members=OrgMembers(items=tuple(
            OrgMember(login=login, id=n + 1, role=role)  # type: ignore[arg-type]
            for n, (login, role) in enumerate((members or {}).items())
        )),
        saml=SamlIdentities(available=saml is not None, items=tuple(
            SamlIdentity(name_id=e, login=login) for e, login in (saml or {}).items()
        )),
        attested=AttestedLogins(available=attested is not None, items=tuple(
            AttestedLogin(email=e, login=login) for e, login in (attested or {}).items()
        )),
    )  # fmt: skip


def one(item: Identity, target: TargetPeople, repos: tuple[str, ...] = ()) -> IdentityLink:
    resolution = resolve([item], {}, target, {item.id: repos})
    (link,) = resolution.links
    return link


def test_an_attested_member_of_the_target_is_linked_with_its_role() -> None:
    target = people({"org-owner@example.invalid": "owner-gh"}, members={"owner-gh": "admin"})
    link = one(OWNER, target)
    assert (link.decision, link.method, link.confidence) == ("auto", "attested", 0.99)
    assert (link.target.github_login, link.target.org_role) == ("owner-gh", "owner")


def test_saml_wins_over_an_attestation() -> None:
    target = people({"org-owner@example.invalid": "a"}, {"org-owner@example.invalid": "b"},
                    {"b": "member"})  # fmt: skip
    link = one(OWNER, target)
    assert (link.method, link.target.github_login, link.confidence) == ("saml", "b", 1.0)


def test_an_attested_login_outside_the_org_is_invited_by_login() -> None:
    link = one(OWNER, people({"org-owner@example.invalid": "owner-gh"}))
    assert (link.decision, link.target.invite, link.target.github_login) == (
        "pending_invite", "login", "owner-gh",
    )  # fmt: skip


def test_a_member_with_no_link_is_invited_by_email() -> None:
    link = one(LEAD, people())
    assert (link.decision, link.method, link.target.invite) == ("pending_invite", "invite", "email")


def test_a_guest_waits_for_a_human_as_an_outside_collaborator_on_its_repos() -> None:
    link = one(GUEST, people(), ("checkout-web", "cart-service"))
    assert (link.decision, link.method) == ("needs_human_decision", "guest")
    assert (link.target.outside_collaborator, link.target.repos) == (
        True, ("checkout-web", "cart-service"),
    )  # fmt: skip


def test_a_no_account_author_stays_a_mannequin_with_its_commits() -> None:
    link = one(AUTHOR, people())
    assert (link.decision, link.method, link.target.mannequin, link.commits) == (
        "excluded", "no_account", True, 17,
    )  # fmt: skip


def test_an_attested_no_account_author_is_reclaimed_by_that_login() -> None:
    link = one(
        AUTHOR, people({"rahul@example.invalid": "rahul-gh"}, members={"rahul-gh": "member"})
    )
    assert (link.decision, link.target.github_login, link.target.mannequin) == (
        "auto", "rahul-gh", True,
    )  # fmt: skip


def test_an_unknown_kind_waits_for_a_human() -> None:
    link = one(identity("x", "unknown"), people())
    assert (link.decision, link.method) == ("needs_human_decision", "unknown")


def test_an_inactive_account_is_excluded() -> None:
    assert one(identity("x", "inactive"), people()).decision == "excluded"


def test_a_previous_runs_link_is_reused() -> None:
    held = IdentityLink(identity_id=LEAD.id, kind=LEAD.kind, decision="auto", method="attested",
                        confidence=0.99, target=IdentityTarget(github_login="lead-gh"))  # fmt: skip
    (link,) = resolve([LEAD], {LEAD.id: held}, people(), {}).links
    assert (link.method, link.confidence, link.target.github_login) == (
        "existing_link",
        1.0,
        "lead-gh",
    )


def test_two_identities_attested_to_one_login_are_ambiguous() -> None:
    target = people({"org-owner@example.invalid": "same", "payments-lead@example.invalid": "same"})
    resolution = resolve([OWNER, LEAD], {}, target, {})
    assert (resolution.links, {a.identity.id for a in resolution.ambiguous}) == (
        (),
        {OWNER.id, LEAD.id},
    )


@pytest.mark.parametrize("name", ["build-bot", "noreply", "svc.deploy", "shared"])
def test_a_service_like_member_is_ambiguous(name: str) -> None:
    resolution = resolve([identity(name)], {}, people(), {})
    assert [a.identity.display_name for a in resolution.ambiguous] == [name]


def test_an_ordinary_name_is_not_service_like() -> None:
    assert resolve([identity("robert.botha")], {}, people(), {}).ambiguous == ()


def test_links_come_in_identity_id_order() -> None:
    links = resolve([LEAD, OWNER, AUTHOR], {}, people(), {}).links
    assert [link.identity_id for link in links] == sorted([LEAD.id, OWNER.id, AUTHOR.id])


def test_an_auto_link_names_its_login() -> None:
    with pytest.raises(ValidationError, match="github_login"):
        IdentityLink(identity_id=LEAD.id, kind=LEAD.kind, decision="auto", method="attested",
                     confidence=1)  # fmt: skip


SHARED = Ambiguous(LEAD, ("shared_login",), ("lead-gh",))
PROPOSAL = IdentityProposal(decision="link", github_login="lead-gh", confidence=0.9,
                            reason="The display name matches the login.")  # fmt: skip


def test_the_agent_sees_the_address_split_never_whole() -> None:
    facts = facts_of(SHARED)
    assert (facts.address_local, facts.address_domain) == ("payments-lead", "example.invalid")
    assert "payments-lead@example.invalid" not in facts.model_dump_json()
    assert (facts.candidate_logins, facts.reasons) == (("lead-gh",), ("shared_login",))


def test_a_proposal_waits_for_a_human_with_its_reason() -> None:
    link = proposed_link(SHARED, PROPOSAL)
    assert (link.decision, link.method, link.proposed, link.confidence) == (
        "needs_human_decision", "agent", "link", 0.9,
    )  # fmt: skip
    assert link.notes == ("ambiguous (shared_login)", PROPOSAL.reason)
    assert choices(link) == (("accept", "exclude"), "accept")


def test_no_proposal_waits_with_exclude_as_the_default() -> None:
    link = proposed_link(SHARED, None)
    assert (link.proposed, link.confidence) == (None, 0.0)
    assert choices(link) == (("invite", "exclude"), "exclude")


def test_an_accepted_link_to_a_member_is_auto_with_its_role() -> None:
    members = OrgMembers(items=(OrgMember(login="Lead-GH", id=1, role="member"),))
    link = decided_link(proposed_link(SHARED, PROPOSAL), "accept", members)
    assert (link.decision, link.target.org_role) == ("auto", "member")


def test_an_accepted_link_to_someone_outside_the_org_is_an_invite_by_login() -> None:
    link = decided_link(proposed_link(SHARED, PROPOSAL), "accept", OrgMembers(items=()))
    assert (link.decision, link.target.invite) == ("pending_invite", "login")


def test_excluding_settles_any_waiting_link() -> None:
    guest = one(GUEST, people(), ("checkout-web",))
    assert decided_link(guest, "exclude", OrgMembers(items=())).decision == "excluded"


def test_a_guest_kept_as_outside_collaborator_is_invited_with_its_repos() -> None:
    guest = one(GUEST, people(), ("checkout-web",))
    assert choices(guest) == (("outside_collaborator", "exclude"), "outside_collaborator")
    link = decided_link(guest, "outside_collaborator", OrgMembers(items=()))
    assert (link.decision, link.target.invite, link.target.repos) == (
        "pending_invite", "email", ("checkout-web",),
    )  # fmt: skip


def test_an_unknown_kind_is_invited_by_default() -> None:
    assert choices(one(identity("x", "unknown"), people()))[1] == "invite"


def test_a_link_must_name_its_login_and_nothing_else_does() -> None:
    with pytest.raises(ValidationError, match="github_login"):
        IdentityProposal(decision="link", confidence=0.5, reason="r")
    with pytest.raises(ValidationError, match="github_login"):
        IdentityProposal(decision="invite", github_login="x", confidence=0.5, reason="r")


def test_an_agent_is_never_more_than_095_sure() -> None:
    with pytest.raises(ValidationError):
        IdentityProposal(decision="exclude", confidence=0.96, reason="r")


def ace(subject: str, repository: str | None, allow: tuple[str, ...] = ("read",)) -> Any:
    ace.count = getattr(ace, "count", 0) + 1  # type: ignore[attr-defined]
    from urmp_contracts.canonical.access import AccessControlEntry

    resource: dict[str, Any] = {"kind": "project", "project": "p"}
    if repository is not None:
        resource = {"kind": "repository", "project": "p", "repository": repository}
    return AccessControlEntry.model_validate({
        "id": f"ent:contoso-poc:azure-devops:p:access_control_entry:e{ace.count}",  # type: ignore[attr-defined]
        "source": SOURCE, "resource": resource, "subject": {"kind": "identity", "id": subject},
        "allow": list(allow), "deny": [] if allow else ["contribute"],
    })  # fmt: skip


def test_a_guest_is_offered_the_repositories_it_holds_direct_entries_on() -> None:
    entries = [ace(GUEST.id, "cart-service"), ace(GUEST.id, "checkout-web"),
               ace(GUEST.id, None), ace(GUEST.id, "denied-only", allow=())]  # fmt: skip
    assert repos_of(entries) == {GUEST.id: ("cart-service", "checkout-web")}
