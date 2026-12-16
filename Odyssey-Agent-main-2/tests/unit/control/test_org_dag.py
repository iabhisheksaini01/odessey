import re
from dataclasses import replace
from typing import Any

import pytest
from extraction_rig import PACK
from urmp_contracts.errors import ConfigError
from urmp_contracts.identity_map import IdentityLink
from urmp_contracts.org_dag import PlannedOp
from urmp_contracts.reconcile import (
    PROPERTY,
    REPO,
    RULESET,
    TEAM,
    DesiredObject,
    ReconcileItem,
    reconcile_decision_id,
)
from urmp_contracts.skills import Skill
from urmp_control.engines.dag import INVITATION, build_dag
from urmp_control.engines.reconcile import classify

pytestmark = pytest.mark.unit

# Doc 10, 10.1's org DAG (ADR-057), on the pack's target skills: one operation per action, at its
# level, after what it needs; a human's answer renames, replaces or skips.
RUN = "run_0007"
SKILLS: dict[str, Skill] = {
    s.front_matter.entity: s for s in PACK.skills.values() if s.front_matter.provider == "github"
}


def team(slug: str, parent: str | None = None, *repos: str) -> DesiredObject:
    item: dict[str, Any] = {
        "slug": slug, "name": slug, "id": None, "parent": parent, "privacy": "closed",
        "members": [], "repos": [{"name": r, "role": "write"} for r in repos],
    }  # fmt: skip
    return DesiredObject(entity=TEAM, item=item, sources=(f"group:{slug}",))


def repo(name: str, **properties: str) -> DesiredObject:
    item: dict[str, Any] = {"name": name, "id": None, "visibility": "private", "archived": False,
            "default_branch": "main", "empty": True, "custom_properties": properties}  # fmt: skip
    return DesiredObject(entity=REPO, item=item, sources=(f"repository:{name}",))


def ruleset(repository: str, *bypass: str) -> DesiredObject:
    item: dict[str, Any] = {"id": None, "name": "[urmp] main", "repository": repository,
            "source_type": "Repository", "target": "branch", "enforcement": "active",
            "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
            "rules": [{"type": "deletion", "parameters": None}],
            "bypass_actors": [{"actor_id": None, "actor_type": "Team", "bypass_mode": "always",
                               "team": t} for t in bypass]}  # fmt: skip
    return DesiredObject(entity=RULESET, item=item)


def prop(name: str) -> DesiredObject:
    item: dict[str, Any] = {"org": "contoso-target", "property_name": name, "value_type": "string",
            "required": False, "default_value": None, "description": "d", "allowed_values": None,
            "values_editable_by": "org_actors"}  # fmt: skip
    return DesiredObject(entity=PROPERTY, item=item)


# Every object absent, then the answers given for the labels named.
def plan(desired: list[DesiredObject], answers: dict[str, str] | None = None,
         classes: dict[str, str] | None = None, invites: tuple[IdentityLink, ...] = (),
         invite_teams: dict[str, tuple[str, ...]] | None = None,
         sources: dict[str, str] | None = None, left_out: tuple[str, ...] = (),
         ) -> tuple[list[PlannedOp], list[Any]]:  # fmt: skip
    items = []
    for item in classify(desired, [], SKILLS):
        kind = (classes or {}).get(item.label)
        if kind is None:
            items.append(item)
            continue
        if kind in ("identical", "equivalent"):
            items.append(item.model_copy(update={"classification": kind, "action": "skip"}))
            continue
        skill = SKILLS[item.entity].front_matter
        options = ("reapply", "adopt") if kind == "drift" else tuple(
            o.key for o in skill.conflict_options
        )  # fmt: skip
        items.append(ReconcileItem.model_validate({
            **item.model_dump(), "classification": kind, "action": "decide",
            "options": options, "default": options[0],
            "choice": (answers or {}).get(item.label, options[0]),
        }))  # fmt: skip
    chosen = {(i.entity, i.key): (sources or {})[i.label] for i in items
              if i.label in (sources or {})}  # fmt: skip
    out = {(i.entity, i.key) for i in items if i.label in left_out}
    out |= {(INVITATION, i) for i in left_out if i.startswith("ent:")}
    dag = build_dag(RUN, desired, items, SKILLS, invites, invite_teams or {}, chosen, out)
    return dag.operations, dag.dropped


def by(ops: list[PlannedOp], kind: str, target: str) -> PlannedOp:
    (op,) = [o for o in ops if o.kind == kind and o.target == target]
    return op


def test_operations_run_level_by_level_after_what_they_reference() -> None:
    ops, dropped = plan(
        [
            prop("ado_project"),
            team("payments", None, "payments-api"),
            repo("payments-api", ado_project="Payments"),
            ruleset("payments-api"),
        ]
    )
    assert [(o.level, o.kind, o.target) for o in ops] == [
        (1, "create", "ado_project"),
        (2, "create", "payments"),
        (3, "create", "payments-api"),
        (3, "set_default_branch", "payments-api"),
        (3, "set_properties", "payments-api"),
        (4, "grant_repos", "payments"),
        (5, "create", "payments-api/[urmp] main"),
    ]
    assert dropped == []
    grant = by(ops, "grant_repos", "payments")
    befores = {e.before for e in grant.after}
    assert by(ops, "create", "payments-api").operation_id in befores
    assert by(ops, "create", "payments").operation_id in befores
    assert [o.order for o in ops] == list(range(len(ops)))


def test_a_child_team_waits_for_its_parent() -> None:
    ops, _ = plan([team("payments-leads", "payments"), team("payments")])
    child = by(ops, "create", "payments-leads")
    (edge,) = child.after
    assert (edge.type, edge.before) == ("containment", by(ops, "create", "payments").operation_id)
    assert child.order > by(ops, "create", "payments").order


def test_a_renamed_object_is_created_under_its_new_name_and_referenced_by_it() -> None:
    desired = [repo("common-lib"), team("platform", None, "common-lib"), ruleset("common-lib")]
    ops, _ = plan(desired, classes={"code.repo:common-lib": "conflict"})
    created = by(ops, "create", "common-lib-ado")
    assert created.item["name"] == "common-lib-ado"
    assert created.decision == reconcile_decision_id(REPO, '["common-lib"]')
    assert by(ops, "grant_repos", "platform").item["repos"] == [
        {"name": "common-lib-ado", "role": "write"}
    ]
    assert by(ops, "create", "common-lib-ado/[urmp] main").item["repository"] == "common-lib-ado"


def test_what_needs_a_skipped_repository_is_dropped_with_why() -> None:
    desired = [repo("legacy"), team("payments", None, "legacy"), ruleset("legacy")]
    ops, dropped = plan(desired, {"code.repo:legacy": "skip"}, {"code.repo:legacy": "conflict"})
    assert [(o.kind, o.target) for o in ops] == [("create", "payments")]
    assert sorted((d.kind, d.target) for d in dropped) == [
        ("create", "legacy"), ("create", "legacy/[urmp] main"), ("grant_repos", "payments"),
    ]  # fmt: skip
    grant = next(d for d in dropped if d.kind == "grant_repos")
    assert grant.why == "needs code.repo legacy, which a human chose to skip"


# ADR-079: what a human leaves out of the migration goes the way a skip does.
def test_a_repository_left_out_drops_what_needs_it_with_why() -> None:
    desired = [repo("legacy"), repo("payments-api"), team("payments", None, "legacy"),
               ruleset("legacy")]  # fmt: skip
    ops, dropped = plan(desired, left_out=("code.repo:legacy",))
    assert ("create", "legacy") not in [(o.kind, o.target) for o in ops]
    assert ("create", "payments-api") in [(o.kind, o.target) for o in ops]
    needs = "needs code.repo legacy, which a human chose to leave out"
    assert {(d.kind, d.target): d.why for d in dropped} == {
        ("create", "legacy"): "a human chose to leave out",
        ("create", "legacy/[urmp] main"): needs,
        ("grant_repos", "payments"): needs,
    }


def test_a_team_left_out_keeps_its_repositories() -> None:
    ops, dropped = plan([repo("payments-api"), team("payments", None, "payments-api")],
                        left_out=("identity.team:payments",))  # fmt: skip
    assert ("create", "payments-api") in [(o.kind, o.target) for o in ops if o.entity == REPO]
    assert not [o for o in ops if o.entity == TEAM]
    assert [(d.kind, d.target) for d in dropped] == [("create", "payments")]


def test_an_invitation_left_out_is_not_sent() -> None:
    ops, dropped = plan([], invites=(GUEST,), left_out=(GUEST.identity_id,))
    assert ops == []
    assert [(d.kind, d.why) for d in dropped] == [("invite", "a human chose to leave out")]


def test_replacing_deletes_the_existing_object_first() -> None:
    ops, _ = plan([repo("common-lib")], {"code.repo:common-lib": "delete_existing"},
                  {"code.repo:common-lib": "conflict"})  # fmt: skip
    delete, create = by(ops, "delete", "common-lib"), by(ops, "create", "common-lib")
    assert delete.order < create.order
    assert [e.before for e in create.after] == [delete.operation_id]


def test_an_adopted_team_has_no_operation_and_its_children_need_nothing() -> None:
    ops, dropped = plan([team("payments"), team("payments-leads", "payments")],
                        {"identity.team:payments": "adopt_existing"},
                        {"identity.team:payments": "conflict"})  # fmt: skip
    assert [(o.kind, o.target) for o in ops] == [("create", "payments-leads")]
    assert by(ops, "create", "payments-leads").after == ()
    assert dropped == []


RULE = "code.ruleset:api/branch/~DEFAULT_BRANCH"


def test_a_drift_is_reapplied_as_an_update_or_adopted() -> None:
    desired = [repo("api"), ruleset("api")]
    exists = {"code.repo:api": "identical"}
    reapplied, _ = plan(desired, classes={**exists, RULE: "drift"})
    assert [o.kind for o in reapplied] == ["update"]
    adopted, _ = plan(desired, {RULE: "adopt"}, {**exists, RULE: "drift"})
    assert adopted == []


def test_pending_invitations_are_level_two_operations() -> None:
    link = IdentityLink.model_validate({
        "identity_id": "ent:t:azure-devops:aad:identity:dev", "kind": "member",
        "decision": "pending_invite", "method": "invite", "confidence": 1.0,
        "target": {"invite": "email"},
    })  # fmt: skip
    ops, _ = plan([], invites=(link,))
    (op,) = ops
    assert (op.kind, op.entity, op.level) == ("invite", "identity.invitation", 2)


# Doc 10, 12.3 (ADR-069): an invitation names the teams the person's groups become, so GitHub adds
# them on acceptance; it waits for those teams, under the names they are created with.
GUEST = IdentityLink.model_validate({
    "identity_id": "ent:t:azure-devops:aad:identity:guest", "kind": "member",
    "decision": "pending_invite", "method": "invite", "confidence": 1.0,
    "target": {"invite": "email"},
})  # fmt: skip


def test_an_invitation_carries_its_teams_and_waits_for_them() -> None:
    ops, _ = plan([team("payments"), team("payments-leads", "payments")], invites=(GUEST,),
                  invite_teams={GUEST.identity_id: ("payments-leads",)})  # fmt: skip
    (invite,) = [o for o in ops if o.kind == "invite"]
    assert invite.item["teams"] == ["payments-leads"]
    leads = by(ops, "create", "payments-leads")
    assert leads.operation_id in {e.before for e in invite.after}


def test_an_invitation_names_a_renamed_team_by_its_new_name() -> None:
    ops, _ = plan([team("payments")], invites=(GUEST,),
                  invite_teams={GUEST.identity_id: ("payments",)},
                  classes={"identity.team:payments": "conflict"})  # fmt: skip
    (invite,) = [o for o in ops if o.kind == "invite"]
    assert invite.item["teams"] == ["payments-ado"]


def test_an_invitation_without_teams_names_none() -> None:
    ops, _ = plan([], invites=(GUEST,))
    (invite,) = ops
    assert invite.item["teams"] == []


def test_a_cycle_fails_the_plan_and_names_it() -> None:
    with pytest.raises(
        ConfigError, match=re.escape("cycle: identity.team:a -> identity.team:b -> identity.team:a")
    ):
        plan([team("a", "b"), team("b", "a")])


def test_a_renamed_teams_children_nest_under_its_new_name() -> None:
    ops, dropped = plan([team("payments"), team("payments-leads", "payments")],
                        classes={"identity.team:payments": "conflict"})  # fmt: skip
    child = by(ops, "create", "payments-leads")
    assert child.item["parent"] == "payments-ado"
    assert [e.before for e in child.after] == [by(ops, "create", "payments-ado").operation_id]
    assert dropped == []


def test_a_grant_on_a_repository_the_plan_does_not_hold_leaves_only_that_one_out() -> None:
    ops, dropped = plan([repo("payments-api"), team("payments", None, "payments-api", "P.wiki")])
    assert by(ops, "grant_repos", "payments").item["repos"] == [
        {"name": "payments-api", "role": "write"}
    ]
    (left_out,) = dropped
    assert (left_out.kind, left_out.target) == ("grant_repos", "payments -> P.wiki")
    assert left_out.why == "needs code.repo P.wiki, which the plan does not hold"


# A skill whose object would wait for a later level is a plan bug, never reordered (ADR-057).
def test_an_edge_to_a_later_level_fails_the_plan() -> None:
    skill = SKILLS[RULESET]
    matter = skill.front_matter
    assert matter.operations is not None
    early = matter.model_copy(
        update={"operations": matter.operations.model_copy(update={"level": 1})}
    )
    skills = {**SKILLS, RULESET: replace(skill, front_matter=early)}
    desired = [repo("api"), ruleset("api")]
    items = classify(desired, [], skills)
    with pytest.raises(ConfigError, match=re.escape("at L1 needs code.repo:api at L3")):
        build_dag(RUN, desired, items, skills)


# Doc 10, 12.3 L3 (ADR-070): LFS after the import, then the default branch and property values.
def test_an_imported_repository_pushes_its_lfs_after_the_import() -> None:
    api = repo("api", ado_project="Payments")
    api.item.update(uses_lfs=True)
    ops, _ = plan([prop("ado_project"), api])
    assert [(o.level, o.kind) for o in ops if o.target == "api"] == [
        (3, "create"), (3, "push_lfs"), (3, "set_default_branch"), (3, "set_properties"),
    ]  # fmt: skip
    create = by(ops, "create", "api").operation_id
    assert create in {e.before for e in by(ops, "push_lfs", "api").after}


def disabled(name: str) -> DesiredObject:
    found = repo(name, ado_project="Payments")
    found.item.update(uses_lfs=True, archived=True)
    return found


# A source disabled in ADO (ADR-070): by default an archived placeholder, archived at L6 after its
# rulesets; nothing is imported or pushed.
def test_a_disabled_source_is_a_placeholder_archived_after_its_rulesets() -> None:
    ops, _ = plan([prop("ado_project"), disabled("legacy"), ruleset("legacy")])
    assert [(o.level, o.kind) for o in ops if o.target.startswith("legacy")] == [
        (3, "create_placeholder"), (3, "set_properties"), (5, "create"), (6, "archive"),
    ]  # fmt: skip
    placeholder = by(ops, "create_placeholder", "legacy")
    assert placeholder.item["placeholder"] is True
    assert placeholder.operation_id in {e.before for e in by(ops, "archive", "legacy").after}


# A human chose to import it: the source is enabled first and disabled again after its LFS.
def test_an_imported_disabled_source_is_enabled_first_and_disabled_after_its_lfs() -> None:
    label = "code.repo:legacy"
    ops, _ = plan([prop("ado_project"), disabled("legacy")], sources={label: "enable_import"})
    mine = [o for o in ops if o.target == "legacy"]
    assert sorted(o.kind for o in mine) == sorted([
        "enable_source", "create", "push_lfs", "set_default_branch", "set_properties",
        "disable_source", "archive",
    ])  # fmt: skip
    enable, create = by(ops, "enable_source", "legacy"), by(ops, "create", "legacy")
    assert enable.operation_id in {e.before for e in create.after}
    after_disable = {e.before for e in by(ops, "disable_source", "legacy").after}
    assert {create.operation_id, by(ops, "push_lfs", "legacy").operation_id} <= after_disable
    assert enable.order < create.order < by(ops, "disable_source", "legacy").order


def test_a_repository_without_lfs_or_archiving_gets_neither() -> None:
    ops, _ = plan([repo("api")])
    assert {o.kind for o in ops} == {"create", "set_default_branch"}


def test_an_objects_follow_ups_go_with_it() -> None:
    ops, dropped = plan([repo("api"), team("payments-leads", "missing-parent", "api")])
    assert [(o.kind, o.target) for o in ops] == [("create", "api"), ("set_default_branch", "api")]
    assert sorted((d.kind, d.why) for d in dropped) == [
        ("create", "needs identity.team missing-parent, which the plan does not hold"),
        ("grant_repos", "its identity.team is dropped"),
    ]


def test_only_a_pending_invitation_is_an_operation() -> None:
    settled = IdentityLink.model_validate({
        "identity_id": "ent:t:azure-devops:aad:identity:dev", "kind": "member",
        "decision": "auto", "method": "saml", "confidence": 1.0,
        "target": {"github_login": "dev-gh", "invite": "login"},
    })  # fmt: skip
    ops, _ = plan([], invites=(settled,))
    assert ops == []


# Doc 10, 12.3 L4 (ADR-071): a collaborator and a CODEOWNERS at L4, after their repository, under
# the name a conflict answer gave it.
def test_access_at_l4_waits_for_its_repository_under_its_new_name() -> None:
    person = DesiredObject(entity="code.collaborator",
                           item={"repository": "common-lib", "login": "dev-gh",
                                 "permission": "push"}, sources=("grant:1",))  # fmt: skip
    owners = DesiredObject(entity="code.codeowners",
                           item={"repository": "common-lib", "header": "# h",
                                 "lines": ["# h", "/src/ @t"]}, sources=("policy:1",))  # fmt: skip
    ops, _ = plan([repo("common-lib"), person, owners],
                  classes={"code.repo:common-lib": "conflict"})  # fmt: skip
    create = by(ops, "create", "common-lib-ado").operation_id
    for entity in ("code.collaborator", "code.codeowners"):
        (access,) = [o for o in ops if o.entity == entity]
        assert access.level == 4
        assert access.item["repository"] == "common-lib-ado"
        assert create in {e.before for e in access.after}


# ADR-074: a claim at L6, after the imports that make the mannequins.
def test_a_mannequin_claim_runs_at_l6() -> None:
    claim = DesiredObject(entity="identity.mannequin",
                          item={"email_sha256": "sha256:" + "a" * 64, "login": "dev-gh"},
                          sources=("identity:1",))  # fmt: skip
    ops, _ = plan([repo("api"), claim])
    (made,) = [o for o in ops if o.entity == "identity.mannequin"]
    assert (made.level, made.kind) == (6, "create")
    assert made.order > max(o.order for o in ops if o.entity == "code.repo")
