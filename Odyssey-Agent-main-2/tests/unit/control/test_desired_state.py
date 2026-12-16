from dataclasses import replace
from typing import Any

import pytest
from mapping_harness import MAPPINGS_DIR, PACK_VERSION, SKILLS_DIR
from pydantic import JsonValue
from urmp_contracts.canonical.access import AccessGrant, BypassGrant
from urmp_contracts.canonical.identity import Membership
from urmp_contracts.digest import email_digest
from urmp_contracts.identity_map import IdentityLink
from urmp_contracts.reconcile import ISSUE_TYPE, PROPERTY, REPO, RULESET, TEAM, DesiredObject
from urmp_contracts.skill_pack import load_skill_pack
from urmp_contracts.tools.github import CustomProperty
from urmp_control.engines.desired import (
    CODEOWNERS_HEADER,
    GitHubMaps,
    Records,
    desired_state,
    policy_lowerings,
)
from urmp_control.engines.mapping.dsl import load_map_file
from urmp_control.engines.mapping.engine import MapContext

pytestmark = pytest.mark.unit

# Doc 10, 9.2's desired state (ADR-056): canonical records through the canonical__github maps,
# shaped as the target skills' reads return objects.
T = "contoso-poc"
(RULESET_SKILL,) = [
    s for s in load_skill_pack(SKILLS_DIR).skills.values()
    if s.front_matter.provider == "github" and s.front_matter.entity == RULESET
]  # fmt: skip
(WEBHOOK_SKILL,) = [
    s for s in load_skill_pack(SKILLS_DIR).skills.values()
    if s.front_matter.provider == "github" and s.front_matter.entity == "integrations.webhook"
]  # fmt: skip
MAPS = GitHubMaps(
    repository=load_map_file(MAPPINGS_DIR / "canonical__github" / "repository.map.yaml"),
    group=load_map_file(MAPPINGS_DIR / "canonical__github" / "group.map.yaml"),
    policy=load_map_file(MAPPINGS_DIR / "canonical__github" / "policy.map.yaml"),
    issue_type=load_map_file(MAPPINGS_DIR / "canonical__github" / "issue-type.map.yaml"),
    rule_parameters=RULESET_SKILL.front_matter.rule_parameters,
    webhook_events=WEBHOOK_SKILL.front_matter.event_map,
)
TARGET: dict[str, JsonValue] = {
    "plan": "enterprise",
    "flavor": "ghec",
    "emu": False,
    "project_property": "ado_project",
}
CTX = MapContext(PACK_VERSION, {"target": TARGET})
SRC = {"provider": "azure-devops", "ref": "r", "skill": "azure-devops/code.repo@0.3.0"}


def eid(scope: str, entity: str, key: str) -> str:
    return f"ent:{T}:azure-devops:{scope}:{entity}:{key}"


def repository(name: str, project: str = "Payments", **changes: Any) -> dict[str, Any]:
    return {"id": eid(project, "repository", name), "source": SRC, "entity": "repository",
            "name": name, "project": project, "default_branch": "refs/heads/main",
            "is_disabled": False, "size_bytes": 1, **changes}  # fmt: skip


def group(name: str, project: str | None = "Payments") -> dict[str, Any]:
    return {"id": eid(project or "org", "group", name.lower().replace(" ", "-")), "source": SRC,
            "entity": "group", "name": name, "project": project, "origin": "platform"}  # fmt: skip


PERSON, GUEST = eid("aad", "identity", "dev"), eid("aad", "identity", "guest")
ACE = eid("Payments", "access_control_entry", "a1")
LEADS = group("Payments-Leads")


def link(identity: str, decision: str, **target: Any) -> IdentityLink:
    return IdentityLink.model_validate({"identity_id": identity, "kind": "member",
                                        "decision": decision, "method": "attested",
                                        "confidence": 0.99, "target": target})  # fmt: skip


def membership(group_id: str, member: str) -> Membership:
    key = member.rsplit(":", 1)[1]
    return Membership.model_validate({"id": eid("org", "membership", key), "source": SRC,
                                      "group": group_id, "member": member,
                                      "member_kind": "identity"})  # fmt: skip


def grant(group_id: str, repo: str, role: str) -> AccessGrant:
    return AccessGrant.model_validate({
        "id": eid("Payments", "access_grant", repo), "source": SRC,
        "principal": {"kind": "group", "id": group_id},
        "resource": {"kind": "repository", "project": "Payments", "repository": repo},
        "role": role, "derived_from": [ACE],
    })  # fmt: skip


def policy(key: str, rule: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {"id": eid("Payments", "policy", key), "source": SRC, "entity": "policy",
            "scope": {"kind": "repository", "project": "Payments", "repository": "payments-api",
                      "ref": None},
            "ref_pattern": "refs/heads/main", "enforcement": "blocking", "rule": rule,
            "lowering": "native", **changes}  # fmt: skip


def of(objects: list[DesiredObject], entity: str) -> list[dict[str, Any]]:
    return [o.item for o in objects if o.entity == entity]


def test_a_repository_is_new_and_empty_with_its_project_property() -> None:
    found = desired_state(Records(repositories=[repository("payments-api")]), MAPS, CTX,
                          project_property="ado_project")  # fmt: skip
    (repo,) = of(found.objects, REPO)
    assert repo == {"name": "payments-api", "id": None, "visibility": "private", "archived": False,
                    "default_branch": "main", "empty": True, "uses_lfs": False,
                    "custom_properties": {"ado_project": "Payments"}}  # fmt: skip


# ADR-070: GEI leaves LFS objects behind, so the desired repository says whether there are any.
def test_a_repository_that_uses_lfs_says_so() -> None:
    found = desired_state(Records(repositories=[repository("payments-api", uses_lfs=True)]),
                          MAPS, CTX)  # fmt: skip
    (repo,) = of(found.objects, REPO)
    assert repo["uses_lfs"] is True


def test_a_project_wiki_is_not_a_repository() -> None:
    wiki = repository("Payments.wiki", purpose="project_wiki")
    found = desired_state(Records(repositories=[wiki]), MAPS, CTX)
    assert of(found.objects, REPO) == []
    assert any("GitHub wiki" in note for note in found.notes)


def test_teams_are_named_like_the_doc_with_known_members_and_repo_roles() -> None:
    records = Records(
        groups=[group("Payments Team"), LEADS, group("Contributors")],
        memberships=[membership(LEADS["id"], PERSON), membership(LEADS["id"], GUEST)],
        grants=[grant(LEADS["id"], "payments-api", "maintain")],
        links=[link(PERSON, "auto", github_login="dev-gh"),
               link(GUEST, "pending_invite", invite="email")],
    )  # fmt: skip
    teams = {t["slug"]: t for t in of(desired_state(records, MAPS, CTX).objects, TEAM)}
    assert sorted(teams) == ["payments", "payments-contributors", "payments-leads"]
    assert teams["payments-leads"]["members"] == [{"login": "dev-gh", "role": "member"}]
    assert teams["payments-leads"]["repos"] == [{"name": "payments-api", "role": "maintain"}]


def test_policies_on_one_branch_merge_into_one_managed_ruleset() -> None:
    records = Records(policies=[
        policy("1", {"kind": "required_approvals", "count": 2, "reset_on_push": True,
                     "exclude_last_pusher_vote": False}),
        policy("2", {"kind": "resolve_threads_before_merge"}),
    ])  # fmt: skip
    (ruleset,) = of(desired_state(records, MAPS, CTX).objects, RULESET)
    assert (ruleset["name"], ruleset["repository"], ruleset["source_type"]) == (
        "[urmp] main", "payments-api", "Repository",
    )  # fmt: skip
    (rule,) = ruleset["rules"]
    assert rule["type"] == "pull_request"
    assert rule["parameters"]["required_approving_review_count"] == 2
    assert rule["parameters"]["required_review_thread_resolution"] is True


def test_an_access_rule_with_bypass_teams_is_its_own_ruleset() -> None:
    bypass = [{"kind": "group", "id": LEADS["id"]}, {"kind": "identity", "id": PERSON}]
    records = Records(
        groups=[LEADS],
        policies=[policy("3", {"kind": "block_force_push", "bypass": bypass},
                         ref_pattern="refs/heads/*")],
    )  # fmt: skip
    found = desired_state(records, MAPS, CTX)
    (ruleset,) = of(found.objects, RULESET)
    assert ruleset["name"] == "[urmp] all branches (non_fast_forward)"
    assert [a["team"] for a in ruleset["bypass_actors"]] == ["payments-leads"]
    assert any("GitHub lets only teams" in note for note in found.notes)


def test_custom_properties_pass_through_as_definitions() -> None:
    prop = CustomProperty(org="contoso-target", property_name="ado_project",
                          value_type="single_select", required=False, default_value=None,
                          description="d", allowed_values=("Payments",),
                          values_editable_by="org_actors")  # fmt: skip
    (item,) = of(desired_state(Records(), MAPS, CTX, [prop]).objects, PROPERTY)
    assert item["allowed_values"] == ["Payments"]


def team_record(name: str, admins: list[str], project: str = "Payments") -> dict[str, Any]:
    return {"id": eid(project, "team", name.lower()), "source": SRC, "entity": "team",
            "name": name, "project": project, "admins": admins}  # fmt: skip


# Doc 10, 12.3 (ADR-069): an ADO team's admins maintain its GitHub team, once they are members
# of the organization; an admin still to be invited is not added (adding would invite them).
def test_a_team_admin_who_is_an_org_member_maintains_the_team() -> None:
    records = Records(
        groups=[LEADS],
        memberships=[membership(LEADS["id"], PERSON), membership(LEADS["id"], GUEST)],
        links=[link(PERSON, "auto", github_login="dev-gh"),
               link(GUEST, "pending_invite", invite="email")],
        teams=[team_record("Payments-Leads", [PERSON, GUEST])],
    )  # fmt: skip
    (team,) = of(desired_state(records, MAPS, CTX).objects, TEAM)
    assert team["members"] == [{"login": "dev-gh", "role": "maintainer"}]


def test_an_admin_of_another_projects_team_of_that_name_is_not_a_maintainer() -> None:
    records = Records(
        groups=[LEADS],
        memberships=[membership(LEADS["id"], PERSON)],
        links=[link(PERSON, "auto", github_login="dev-gh")],
        teams=[team_record("Payments-Leads", [PERSON], project="Checkout")],
    )  # fmt: skip
    (team,) = of(desired_state(records, MAPS, CTX).objects, TEAM)
    assert team["members"] == [{"login": "dev-gh", "role": "member"}]


def test_someone_still_to_be_invited_is_given_their_groups_teams() -> None:
    records = Records(
        groups=[group("Payments Team"), LEADS],
        memberships=[membership(LEADS["id"], GUEST), membership(LEADS["id"], PERSON)],
        links=[link(PERSON, "auto", github_login="dev-gh"),
               link(GUEST, "pending_invite", invite="email")],
    )  # fmt: skip
    found = desired_state(records, MAPS, CTX)
    assert found.invite_teams == {GUEST: ("payments-leads",)}


def work_item_type(name: str, project: str = "Payments", **changes: Any) -> dict[str, Any]:
    return {"id": eid(project, "work_item_type", name.lower()), "source": SRC,
            "entity": "work_item_type", "project": project, "name": name,
            "reference_name": f"Custom.{name}", "category": "standard", "color": "CC293D",
            "disabled": False, "states": [], **changes}  # fmt: skip


# Doc 10, 12.3 (ADR-069): one organization issue type per type name, whichever projects use it;
# ADO's internal, Test Plans' and disabled types are left in ADO with a note.
def test_each_type_name_is_one_issue_type_and_kept_types_are_noted() -> None:
    records = Records(work_item_types=[
        work_item_type("Bug"), work_item_type("Bug", project="Checkout"),
        work_item_type("Epic", color="FF7B00"),
        work_item_type("Test Case", category="test"),
        work_item_type("Feedback Request", category="hidden"),
        work_item_type("Risk", disabled=True),
    ])  # fmt: skip
    found = desired_state(records, MAPS, CTX)
    types = of(found.objects, ISSUE_TYPE)
    assert types == [
        {"id": None, "name": "Bug", "color": "red", "is_enabled": True},
        {"id": None, "name": "Epic", "color": "orange", "is_enabled": True},
    ]
    (bug,) = [o for o in found.objects if o.entity == ISSUE_TYPE and o.item["name"] == "Bug"]
    assert len(bug.sources) == 2
    notes = "\n".join(found.notes)
    assert "Test Case is a Test Plans type" in notes
    assert "Risk is disabled in ADO" in notes


# GitHub refuses an issue type named Issue (422, live in 12.3): an issue with no type is one.
def test_the_issue_type_named_issue_stays_an_issue_with_no_type() -> None:
    records = Records(work_item_types=[work_item_type("Issue"), work_item_type("issue", "Checkout"),
                                       work_item_type("Bug")])  # fmt: skip
    found = desired_state(records, MAPS, CTX)
    assert [t["name"] for t in of(found.objects, ISSUE_TYPE)] == ["Bug"]
    assert "Issue becomes a GitHub issue with no type" in "\n".join(found.notes)


def test_someone_invited_by_login_is_not_yet_a_team_member() -> None:
    records = Records(
        groups=[LEADS],
        memberships=[membership(LEADS["id"], PERSON)],
        links=[link(PERSON, "pending_invite", github_login="dev-gh", invite="login")],
    )
    (team,) = of(desired_state(records, MAPS, CTX).objects, TEAM)
    assert team["members"] == []


def test_two_policies_on_one_branch_keep_the_stricter_count() -> None:
    records = Records(policies=[
        policy("1", {"kind": "required_approvals", "count": 1, "reset_on_push": False,
                     "exclude_last_pusher_vote": False}),
        policy("2", {"kind": "required_approvals", "count": 3, "reset_on_push": False,
                     "exclude_last_pusher_vote": False}),
    ])  # fmt: skip
    (ruleset,) = of(desired_state(records, MAPS, CTX).objects, RULESET)
    assert ruleset["rules"][0]["parameters"]["required_approving_review_count"] == 3


# GitHub refuses a pull_request rule without all five review parameters (seen live in the sandbox
# org, ADR-066): a lowering that sets only one gets the others valued to require nothing.
def test_a_rule_gets_the_parameters_github_requires_valued_to_require_nothing() -> None:
    records = Records(policies=[policy("1", {"kind": "allowed_merge_methods",
                                             "methods": ["squash"]})])  # fmt: skip
    (ruleset,) = of(desired_state(records, MAPS, CTX).objects, RULESET)
    assert ruleset["rules"] == [{"type": "pull_request", "parameters": {
        "allowed_merge_methods": ["squash"], "required_approving_review_count": 0,
        "dismiss_stale_reviews_on_push": False, "require_code_owner_review": False,
        "require_last_push_approval": False, "required_review_thread_resolution": False,
    }}]  # fmt: skip


def test_a_value_the_lowering_sets_beats_the_required_default() -> None:
    records = Records(policies=[
        policy("1", {"kind": "required_approvals", "count": 2, "reset_on_push": True,
                     "exclude_last_pusher_vote": False}),
    ])  # fmt: skip
    (ruleset,) = of(desired_state(records, MAPS, CTX).objects, RULESET)
    params = ruleset["rules"][0]["parameters"]
    assert (params["required_approving_review_count"], params["dismiss_stale_reviews_on_push"],
            params["require_code_owner_review"]) == (2, True, False)  # fmt: skip


def test_a_status_check_rule_gets_its_strict_policy() -> None:
    ctx = MapContext(PACK_VERSION, {"target": {**TARGET, "work_item_check": "check-a"}})
    records = Records(policies=[policy("1", {"kind": "work_item_link"})])
    found = desired_state(records, MAPS, ctx, status_checks="enforce")
    (ruleset,) = of(found.objects, RULESET)
    assert ruleset["rules"][0]["parameters"] == {
        "required_status_checks": [{"context": "check-a"}],
        "strict_required_status_checks_policy": False,
    }


def test_a_rule_github_requires_nothing_of_is_left_alone() -> None:
    records = Records(policies=[policy("3", {"kind": "block_force_push", "bypass": []})])
    (ruleset,) = of(desired_state(records, MAPS, CTX).objects, RULESET)
    assert ruleset["rules"] == [{"type": "non_fast_forward", "parameters": None}]


# Doc 10, 10.1 (ADR-057): a project's teams nest under its default team; a role a child would
# inherit from its parent on GitHub is noted, never granted silently.
def test_a_project_team_nests_under_the_default_team() -> None:
    records = Records(groups=[group("Payments Team"), LEADS, group("Platform-Admins", None)])
    teams = {t["slug"]: t for t in of(desired_state(records, MAPS, CTX).objects, TEAM)}
    assert teams["payments-leads"]["parent"] == "payments"
    assert teams["payments"]["parent"] is None
    assert teams["platform-admins"]["parent"] is None


def test_a_role_a_child_would_inherit_is_noted() -> None:
    default = group("Payments Team")
    records = Records(
        groups=[default, LEADS], grants=[grant(default["id"], "payments-api", "write")]
    )
    found = desired_state(records, MAPS, CTX)
    assert "team payments-leads would inherit from payments: payments-api (write)" in found.notes


def test_a_role_the_child_holds_itself_is_not_noted() -> None:
    default = group("Payments Team")
    grants = [
        grant(default["id"], "payments-api", "write"),
        grant(LEADS["id"], "payments-api", "write"),
    ]
    found = desired_state(Records(groups=[default, LEADS], grants=grants), MAPS, CTX)
    assert not any("would inherit" in note for note in found.notes)


# Doc 10, 10.2 (ADR-058): each policy's lowering and the repositories it reaches, for the lanes.
def test_each_policy_lowering_reaches_its_repositories() -> None:
    project_wide = policy("4", {"kind": "resolve_threads_before_merge"},
                          scope={"kind": "project", "project": "Payments", "repository": None,
                                 "ref": None})  # fmt: skip
    records = Records(
        repositories=[repository("payments-api"), repository("payments-worker")],
        policies=[policy("1", {"kind": "resolve_threads_before_merge"}), project_wide,
                  policy("2", {"kind": "path_owners", "paths": ["/a/*"],
                               "owners": [{"kind": "identity", "id": PERSON}]})],
    )  # fmt: skip
    found = policy_lowerings(records, MAPS, CTX)
    assert sorted(found) == [
        ("Payments/payments-api", "native"),
        ("Payments/payments-api", "native"),
        ("Payments/payments-api", "pending"),
        ("Payments/payments-worker", "native"),
    ]


# Doc 10, 12.3 L4 (ADR-071): a person's direct access, for a person with a GitHub login now.
def test_a_persons_direct_grant_is_a_collaborator_once_they_have_a_login() -> None:
    def direct(identity: str, repo: str, role: str) -> AccessGrant:
        return AccessGrant.model_validate({
            "id": eid("Payments", "access_grant", f"{identity.rsplit(':', 1)[1]}-{repo}"),
            "source": SRC,
            "principal": {"kind": "identity", "id": identity},
            "resource": {"kind": "repository", "project": "Payments", "repository": repo},
            "role": role, "derived_from": [ACE], "flags": ["direct_grant"],
        })  # fmt: skip

    records = Records(
        repositories=[repository("payments-api")],
        grants=[direct(PERSON, "payments-api", "write"), direct(GUEST, "payments-api", "read")],
        links=[
            link(PERSON, "auto", github_login="dev-gh"),
            link(GUEST, "pending_invite", invite="email"),
        ],
    )
    found = desired_state(records, MAPS, CTX)
    assert of(found.objects, "code.collaborator") == [
        {"repository": "payments-api", "login": "dev-gh", "permission": "push"}
    ]
    assert any("no GitHub login yet" in note for note in found.notes)


# ADR-071: ADO's path-scoped required reviewers become one CODEOWNERS per repository, its header
# first, deeper paths later, since GitHub takes the last line that matches.
def test_path_owners_become_the_repositorys_codeowners() -> None:
    def owners(key: str, paths: list[str], who: str) -> dict[str, Any]:
        rule = {"kind": "path_owners", "paths": paths, "min_approvals": 1,
                "owners": [{"kind": "identity", "id": who}]}  # fmt: skip
        return policy(key, rule, ref_pattern="refs/heads/main")

    records = Records(
        repositories=[repository("payments-api")],
        policies=[owners("p1", ["/src/Billing/Invoices/*"], PERSON),
                  owners("p2", ["/src/*"], PERSON), owners("p3", ["/src/*"], GUEST)],
        links=[link(PERSON, "auto", github_login="dev-gh"),
               link(GUEST, "auto", github_login="guest-gh")],
    )  # fmt: skip
    found = desired_state(records, MAPS, CTX)
    (file,) = of(found.objects, "code.codeowners")
    assert file["repository"] == "payments-api"
    assert file["lines"] == [
        CODEOWNERS_HEADER,
        "/src/* @dev-gh @guest-gh",
        "/src/Billing/Invoices/* @dev-gh",
    ]
    assert file["header"] == CODEOWNERS_HEADER
    assert any("several required reviewers" in note for note in found.notes)


# ADR-071: GitHub takes the last line that matches, so a deeper path comes after a shallower one
# whatever their names.
def test_a_deeper_codeowners_path_comes_after_a_shallower_one() -> None:
    def owners(key: str, paths: list[str]) -> dict[str, Any]:
        rule = {"kind": "path_owners", "paths": paths, "min_approvals": 1,
                "owners": [{"kind": "identity", "id": PERSON}]}  # fmt: skip
        return policy(key, rule, ref_pattern="refs/heads/main")

    records = Records(repositories=[repository("payments-api")],
                      policies=[owners("p1", ["/app/core/*"]), owners("p2", ["/docs/*"])],
                      links=[link(PERSON, "auto", github_login="dev-gh")])  # fmt: skip
    (file,) = of(desired_state(records, MAPS, CTX).objects, "code.codeowners")
    assert file["lines"][1:] == ["/docs/* @dev-gh", "/app/core/* @dev-gh"]


# A team's grant is the team's (ADR-059), never a collaborator, nor a person without a login.
def test_a_group_grant_is_no_collaborator() -> None:
    records = Records(repositories=[repository("payments-api")], groups=[LEADS],
                      grants=[grant(LEADS["id"], "payments-api", "write")])  # fmt: skip
    found = desired_state(records, MAPS, CTX)
    assert of(found.objects, "code.collaborator") == []
    assert not any("no GitHub login" in note for note in found.notes)


# Doc 10, 12.3 L5 (ADR-072): until the pipeline rewire nothing reports a check to GitHub, so by
# default a required check is left out, named in a note; a ruleset of checks alone is not made.
def test_required_checks_wait_for_the_pipeline_rewire() -> None:
    ctx = MapContext(PACK_VERSION, {"target": {**TARGET, "work_item_check": "check-a"}})
    force = policy("3", {"kind": "block_force_push", "bypass": []})
    records = Records(policies=[policy("1", {"kind": "work_item_link"}), force])
    found = desired_state(records, MAPS, ctx)
    (ruleset,) = of(found.objects, RULESET)
    assert [r["type"] for r in ruleset["rules"]] == ["non_fast_forward"]
    assert any("check-a wait for the pipeline rewire" in note for note in found.notes)
    alone = desired_state(Records(policies=[policy("1", {"kind": "work_item_link"})]), MAPS, ctx)
    assert of(alone.objects, RULESET) == []


def bypass(principal: dict[str, str], mode: str, ref: str | None = None) -> BypassGrant:
    resource: dict[str, Any] = {"kind": "branch" if ref else "repository", "project": "Payments",
                                "repository": "payments-api", "ref": ref}  # fmt: skip
    if ref is None:
        resource.pop("ref")
    return BypassGrant.model_validate({
        "id": eid("Payments", "bypass_grant", f"{principal['id'].rsplit(':', 1)[1]}-{mode}"),
        "source": SRC, "principal": principal, "resource": resource, "mode": mode,
        "derived_from": [ACE],
    })  # fmt: skip


# ADO's "bypass policies when completing a pull request" and "when pushing" become the team's
# bypass mode; always is the wider and wins; a person cannot bypass a GitHub ruleset.
def test_bypass_grants_become_the_teams_bypass_mode() -> None:
    leads = {"kind": "group", "id": LEADS["id"]}
    records = Records(
        repositories=[repository("payments-api")], groups=[LEADS],
        memberships=[membership(LEADS["id"], PERSON)],
        policies=[policy("3", {"kind": "block_force_push", "bypass": []})],
        bypasses=[bypass(leads, "pull_request"), bypass({"kind": "identity", "id": PERSON},
                                                        "always")],
    )  # fmt: skip
    found = desired_state(records, MAPS, CTX)
    (ruleset,) = of(found.objects, RULESET)
    assert ruleset["bypass_actors"] == [{"actor_id": None, "actor_type": "Team",
                                         "bypass_mode": "pull_request",
                                         "team": "payments-leads"}]  # fmt: skip
    assert any("only a team bypasses" in note for note in found.notes)
    both = [bypass(leads, "pull_request"), bypass(leads, "always")]
    for order in (both, both[::-1]):
        (ruleset,) = of(desired_state(replace(records, bypasses=order), MAPS, CTX).objects, RULESET)
        assert ruleset["bypass_actors"][0]["bypass_mode"] == "always"


def test_a_branch_bypass_reaches_only_a_ruleset_on_that_branch() -> None:
    leads = {"kind": "group", "id": LEADS["id"]}
    records = Records(
        repositories=[repository("payments-api")], groups=[LEADS],
        policies=[policy("3", {"kind": "block_force_push", "bypass": []})],
        bypasses=[bypass(leads, "always", ref="refs/heads/release/1.0")],
    )  # fmt: skip
    (ruleset,) = of(desired_state(records, MAPS, CTX).objects, RULESET)
    assert ruleset["bypass_actors"] == []


# Doc 10, 12.3 L6 (ADR-074): a person with an account now claims their mannequin, named by the
# hash of their address; a person still to be invited, or without an address, does not.
def test_a_person_with_an_account_claims_their_mannequin_by_address_hash() -> None:
    def person(identity: str, email: str | None) -> dict[str, Any]:
        return {"id": identity, "kind": "member", "display_name": "x", "email": email}

    records = Records(
        identities=[person(PERSON, "Dev@Example.invalid"), person(GUEST, "guest@example.invalid")],
        links=[link(PERSON, "auto", github_login="dev-gh"),
               link(GUEST, "pending_invite", invite="email")],
    )  # fmt: skip
    found = of(desired_state(records, MAPS, CTX).objects, "identity.mannequin")
    assert found == [{"email_sha256": email_digest("dev@example.invalid"), "login": "dev-gh"}]


# Doc 10, 12.3 L9 (ADR-076): a web hook subscription becomes a GitHub webhook to its receiver,
# inactive, with GitHub's events for the ADO event; a project's becomes one on each of the
# project's repositories, a repository's on that one, an org-wide one on the organization.
HOOK_SRC = {"provider": "azure-devops", "ref": "2f6ea4d1-0c52-4f3a-9d5e-8c1b7a3e6f20",
            "skill": "azure-devops/integrations.service-hook@0.1.0"}  # fmt: skip


def hook(event: str, project: str | None = "Payments", **changes: Any) -> dict[str, Any]:
    return {"id": eid("tfs", "service_hook", event), "source": HOOK_SRC, "entity": "service_hook",
            "project": project, "publisher": "tfs", "event_type": event, "consumer": "webHooks",
            "action": "httpRequest", "enabled": True, "target_host": "hooks.example.invalid",
            "consumer_inputs": ["url"], **changes}  # fmt: skip


def webhooks(records: Records) -> tuple[list[dict[str, Any]], list[str]]:
    found = desired_state(records, MAPS, CTX)
    return of(found.objects, "integrations.webhook"), found.notes


def test_a_project_hook_is_an_inactive_webhook_on_each_of_its_repositories() -> None:
    records = Records(repositories=[repository("payments-api"), repository("payments-worker"),
                                    repository("cart", project="Checkout")],
                      service_hooks=[hook("git.push")])  # fmt: skip
    found, _ = webhooks(records)
    assert [(w["repository"], w["events"], w["active"]) for w in found] == [
        ("payments-api", ["push"], False), ("payments-worker", ["push"], False),
    ]  # fmt: skip
    assert {w["source_subscription"] for w in found} == {HOOK_SRC["ref"]}
    assert {w["target_host"] for w in found} == {"hooks.example.invalid"}


def test_a_repository_hook_is_a_webhook_on_that_repository_only() -> None:
    records = Records(repositories=[repository("payments-api"), repository("payments-worker")],
                      service_hooks=[hook("git.push", repository="payments-worker")])  # fmt: skip
    found, _ = webhooks(records)
    assert [w["repository"] for w in found] == ["payments-worker"]


def test_a_hook_without_a_project_is_an_organization_webhook() -> None:
    records = Records(repositories=[repository("payments-api")],
                      service_hooks=[hook("workitem.created", project=None)])  # fmt: skip
    found, _ = webhooks(records)
    assert [(w["repository"], w["events"]) for w in found] == [(None, ["issues"])]


def test_an_event_github_has_no_webhook_event_for_is_noted_not_planned() -> None:
    records = Records(repositories=[repository("payments-api")],
                      service_hooks=[hook("build.complete")])  # fmt: skip
    found, notes = webhooks(records)
    assert found == []
    assert any("build.complete" in n and "stays in ADO" in n for n in notes)


def test_a_branch_filter_github_cannot_carry_is_noted() -> None:
    filtered = hook("git.push", branch="main", other_filters=["pushedBy"])
    records = Records(repositories=[repository("payments-api")], service_hooks=[filtered])
    found, notes = webhooks(records)
    assert len(found) == 1
    assert any("branch" in n and "main" in n for n in notes)
    assert any("pushedBy" in n for n in notes)


def test_a_filter_on_a_repository_the_plan_does_not_hold_is_noted() -> None:
    records = Records(repositories=[repository("payments-api")],
                      service_hooks=[hook("git.push", repository="gone-repo")])  # fmt: skip
    found, notes = webhooks(records)
    assert found == []
    assert any("gone-repo" in n for n in notes)
