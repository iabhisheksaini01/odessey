from collections.abc import Sequence
from typing import Any

import pytest
from urmp_contracts.canonical.access import AccessControlEntry
from urmp_contracts.canonical.code import Repository
from urmp_contracts.canonical.identity import Identity, Membership
from urmp_control.engines.access import Access, compute_access, downgrade, role_of, widening

pytestmark = pytest.mark.unit

# Effective access and its compilation (doc 10, 8.4; ADR-054), on the doc's cases.
T = "contoso-poc"
SRC = {"provider": "azure-devops", "ref": "r", "skill": "azure-devops/access.acl@0.1.0"}
WRITE = ["read", "contribute", "create_branch", "contribute_to_pull_requests"]


def gid(name: str, scope: str = "p") -> str:
    return f"ent:{T}:azure-devops:{scope}:group:{name}"


def uid(name: str) -> str:
    return f"ent:{T}:azure-devops:aad:identity:{name}"


def person(name: str, kind: str = "member") -> Identity:
    fields: dict[str, Any] = {"id": uid(name), "source": SRC, "kind": kind, "display_name": name,
                              "email": f"{name}@example.invalid"}  # fmt: skip
    if kind != "no_account_author":
        fields["principal_name"] = f"{name}@example.invalid"
    return Identity.model_validate(fields)


COUNT = iter(range(10_000))


def member(group: str, of: str, kind: str = "identity") -> Membership:
    return Membership.model_validate({
        "id": f"ent:{T}:azure-devops:p:membership:m{next(COUNT)}",
        "source": SRC, "group": group, "member": of, "member_kind": kind,
    })  # fmt: skip


def entry(
    subject: str,
    resource: dict[str, Any],
    allow: Sequence[str] = (),
    deny: Sequence[str] = (),
    kind: str = "group",
) -> AccessControlEntry:
    return AccessControlEntry.model_validate({
        "id": f"ent:{T}:azure-devops:p:access_control_entry:e{next(COUNT)}", "source": SRC,
        "resource": resource, "subject": {"kind": kind, "id": subject},
        "allow": list(allow), "deny": list(deny),
    })  # fmt: skip


def repo(project: str, name: str) -> Repository:
    return Repository.model_validate({
        "id": f"ent:{T}:azure-devops:{project}:repository:{name}", "source": SRC,
        "name": name, "project": project, "size_bytes": 1,
    })  # fmt: skip


def project_res(project: str) -> dict[str, Any]:
    return {"kind": "project", "project": project}


def repo_res(project: str, name: str) -> dict[str, Any]:
    return {"kind": "repository", "project": project, "repository": name}


def branch_res(project: str, name: str, ref: str) -> dict[str, Any]:
    return {"kind": "branch", "project": project, "repository": name, "ref": ref}


DEV, LEAD, CONTRACTOR, ADMIN = (
    person("dev"),
    person("lead"),
    person("contractor", "guest"),
    person("admin"),
)
AUTHOR = person("rahul", "no_account_author")
CONTRIBUTORS, LEADS, CONTRACTORS, CHECKOUT, PCA = (
    gid("contributors"),
    gid("leads"),
    gid("contractors"),
    gid("checkout"),
    gid("pca", "org"),
)
RELEASE = "refs/heads/release/1.0"
MEMBERSHIPS = [
    member(CONTRIBUTORS, DEV.id),
    member(LEADS, LEAD.id),
    member(CONTRACTORS, CONTRACTOR.id),
    member(PCA, ADMIN.id),
]
ENTRIES = [
    entry(PCA, {"kind": "org"}, ["read", "contribute", "create_branch", "manage_permissions"]),
    entry(CONTRIBUTORS, project_res("Payments"), WRITE),
    entry(CONTRIBUTORS, branch_res("Payments", "payments-api", RELEASE), deny=["contribute"]),
    entry(LEADS, branch_res("Payments", "payments-api", RELEASE), ["contribute"]),
    entry(LEADS, repo_res("Payments", "payments-api"), ["read", "bypass_pull_request_policies"]),
    entry(CONTRACTORS, project_res("Checkout"), WRITE),
    entry(CHECKOUT, project_res("Checkout"), [*WRITE, "force_push"]),
    entry(CONTRACTORS, repo_res("Checkout", "checkout-web"), deny=["create_branch"]),
    entry(CONTRACTOR.id, repo_res("Checkout", "cart-service"), [*WRITE, "manage_permissions"],
          kind="identity"),
]  # fmt: skip
REPOS = [repo("Payments", "payments-api"), repo("Checkout", "checkout-web"),
         repo("Checkout", "cart-service")]  # fmt: skip


def run(memberships: list[Membership] = MEMBERSHIPS, entries: list[AccessControlEntry] = ENTRIES,
        identities: list[Identity] | None = None) -> Access:  # fmt: skip
    people = identities or [DEV, LEAD, CONTRACTOR, ADMIN, AUTHOR]
    return compute_access(T, people, memberships, entries, REPOS)


def row(access: Access, who: Identity, repository: str) -> dict[str, Any]:
    return next(
        r for r in access.matrix if r["identity"] == who.id and r["resource"].endswith(repository)
    )


def grant(access: Access, principal: str, repository: str) -> Any:
    return next(g for g in access.grants if g.principal.id == principal
                and g.resource.repository == repository)  # fmt: skip


def rules(access: Access, repository: str, kind: str) -> list[Any]:
    return [r for r in access.rules if r.scope.repository == repository and r.rule.kind == kind]


def test_a_developer_writes_with_a_branch_override_on_release() -> None:
    dev = row(run(), DEV, "payments-api")
    assert dev["effective"] == sorted(WRITE)
    assert dev["branch_overrides"] == {RELEASE: {"contribute": False}}
    assert (dev["role"], dev["via"]) == ("write", [CONTRIBUTORS])


def test_a_deny_wins_over_an_allow_on_the_same_level() -> None:
    both = [*MEMBERSHIPS, member(LEADS, DEV.id)]
    deny = entry(LEADS, project_res("Payments"), deny=["contribute"])
    dev = row(run(both, [*ENTRIES, deny]), DEV, "payments-api")
    assert "contribute" not in dev["effective"]


def test_a_more_specific_allow_overrides_an_inherited_deny() -> None:
    deny = entry(CONTRIBUTORS, project_res("Payments"), deny=["create_tag"])
    allow = entry(CONTRIBUTORS, repo_res("Payments", "payments-api"), ["create_tag"])
    dev = row(run(entries=[*ENTRIES, deny, allow]), DEV, "payments-api")
    assert "create_tag" in dev["effective"]


def test_nested_groups_are_expanded_transitively() -> None:
    nested = [member(CONTRIBUTORS, LEADS, "group"), member(LEADS, LEAD.id)]
    lead = row(run(nested), LEAD, "payments-api")
    assert set(WRITE) <= set(lead["effective"])


def test_org_entries_reach_every_repository_and_widen_to_admin() -> None:
    access = run()
    for name in ("payments-api", "checkout-web", "cart-service"):
        g = grant(access, PCA, name)
        assert (g.role, g.flags) == ("admin", ("widens_to_admin",))


def test_the_contractors_direct_grant_is_a_flagged_admin() -> None:
    g = grant(run(), CONTRACTOR.id, "cart-service")
    assert (g.principal.kind, g.role) == ("identity", "admin")
    assert g.flags == ("direct_grant", "guest", "widens_to_admin")


def test_a_create_branch_deny_becomes_a_creation_rule_others_bypass() -> None:
    access = run()
    (creation,) = rules(access, "checkout-web", "restrict_creation")
    assert creation.ref_pattern == "refs/heads/*"
    assert creation.lowering == "emulated"
    assert {p.id for p in creation.rule.bypass} == {CHECKOUT, PCA}
    assert grant(access, CONTRACTORS, "checkout-web").role == "write"
    assert rules(access, "cart-service", "restrict_creation") == []


# Write without create_branch on GitHub could create branches: never widen silently.
def test_write_never_allowed_to_create_branches_also_gets_a_creation_rule() -> None:
    no_create = entry(CHECKOUT, repo_res("Checkout", "cart-service"), deny=["create_branch"])
    access = run(entries=[*ENTRIES, no_create])
    (creation,) = rules(access, "cart-service", "restrict_creation")
    assert CHECKOUT not in {p.id for p in creation.rule.bypass}


def test_a_branch_contribute_deny_becomes_an_update_rule_the_allowed_bypass() -> None:
    (updates,) = rules(run(), "payments-api", "restrict_updates")
    assert updates.ref_pattern == RELEASE
    assert {p.id for p in updates.rule.bypass} == {LEADS, PCA}


def test_a_pull_request_bypass_becomes_a_bypass_grant() -> None:
    (bypass,) = [b for b in run().bypasses if b.principal.id == LEADS]
    assert (bypass.mode, bypass.resource.repository) == ("pull_request", "payments-api")


def test_every_repository_blocks_force_pushes_but_for_who_may() -> None:
    access = run()
    for name in ("payments-api", "checkout-web", "cart-service"):
        (block,) = rules(access, name, "block_force_push")
        expected = {CHECKOUT} if name != "payments-api" else set()
        assert {p.id for p in block.rule.bypass} == expected


def test_a_no_account_author_has_no_row() -> None:
    assert all(r["identity"] != AUTHOR.id for r in run().matrix)


def test_every_grant_names_the_entries_it_came_from() -> None:
    assert all(g.derived_from for g in run().grants)


@pytest.mark.parametrize(
    ("granted", "role", "flags"),
    [
        ({"read"}, "read", ()),
        ({"read", "contribute"}, "write", ()),
        ({"read", "administer", "manage_permissions"}, "admin", ()),
        ({"read", "manage_permissions"}, "admin", ("widens_to_admin",)),
        # ADO no longer grants Administer: its admins hold these rights instead (ADR-054).
        (
            {
                "read",
                "manage_permissions",
                "manage_policies",
                "delete_repository",
                "rename_repository",
            },
            "admin",
            (),
        ),
        ({"read", "manage_permissions", "delete_repository"}, "admin", ("widens_to_admin",)),
        ({"manage_notes"}, None, ()),
        # GitHub write is a ref write; ADO's Readers may comment on pull requests (ADR-054).
        ({"read", "contribute_to_pull_requests"}, "read", ()),
        ({"read", "create_tag"}, "read", ("loses_tag_creation",)),
        ({"read", "create_branch"}, "write", ()),
    ],
)
def test_roles_follow_the_docs_table(
    granted: set[str], role: str | None, flags: tuple[str, ...]
) -> None:
    from urmp_contracts.canonical.access import Permission

    assert role_of(frozenset(Permission(p) for p in granted)) == (role, flags)


# The human's answer (ADR-054): a downgraded principal's widening grants become maintain.
def test_a_downgrade_narrows_only_that_principals_widening_grants() -> None:
    access = downgrade(run(), [CONTRACTOR.id])
    g = grant(access, CONTRACTOR.id, "cart-service")
    assert (g.role, g.flags) == (
        "maintain",
        ("direct_grant", "downgraded", "guest", "widens_to_admin"),
    )
    assert grant(access, PCA, "cart-service").role == "admin"
    assert grant(access, CONTRACTORS, "checkout-web").role == "write"


def test_widening_lists_each_principal_with_its_repositories() -> None:
    found = widening(run())
    assert found[("identity", CONTRACTOR.id)] == ["Checkout/cart-service"]
    assert found[("group", PCA)] == ["Checkout/cart-service", "Checkout/checkout-web",
                                     "Payments/payments-api"]  # fmt: skip


def test_readers_who_comment_on_pull_requests_get_no_creation_rule() -> None:
    readers = "ent:contoso-poc:azure-devops:p:group:readers"
    comment = entry(readers, project_res("Payments"), ["read", "contribute_to_pull_requests"])
    access = run(entries=[e for e in ENTRIES if e.subject.id != CONTRIBUTORS] + [comment])
    assert grant(access, readers, "payments-api").role == "read"
    assert rules(access, "payments-api", "restrict_creation") == []


def test_a_policy_exemption_becomes_an_always_bypass_grant() -> None:
    exempt = entry(LEADS, repo_res("Payments", "payments-api"), ["read", "bypass_policies"])
    access = run(entries=[*ENTRIES, exempt])
    modes = sorted(b.mode for b in access.bypasses if b.principal.id == LEADS)
    assert modes == ["always", "pull_request"]


# A group whose only entry is a deny still narrows its members (ADR-054): it gets no grant of its
# own, but the rules check it and it never bypasses them.
def test_a_deny_only_group_inside_a_writing_group_gets_a_creation_rule() -> None:
    denied = gid("denied")
    nested = [*MEMBERSHIPS, member(CONTRIBUTORS, denied, "group")]
    deny = entry(denied, repo_res("Payments", "payments-api"), deny=["create_branch"])
    access = run(memberships=nested, entries=[*ENTRIES, deny])
    (creation,) = rules(access, "payments-api", "restrict_creation")
    assert denied not in {p.id for p in creation.rule.bypass}
    assert CONTRIBUTORS in {p.id for p in creation.rule.bypass}
    assert all(g.principal.id != denied for g in access.grants)


def test_a_deny_only_group_never_bypasses_an_update_rule() -> None:
    denied = gid("denied")
    nested = [*MEMBERSHIPS, member(LEADS, denied, "group")]
    deny = entry(denied, repo_res("Payments", "payments-api"), deny=["force_push"])
    access = run(memberships=nested, entries=[*ENTRIES, deny])
    (updates,) = rules(access, "payments-api", "restrict_updates")
    assert {p.id for p in updates.rule.bypass} == {LEADS, PCA}
