from typing import Any

import pytest
from extraction_rig import PACK
from urmp_contracts.reconcile import DesiredObject, ReconcileItem
from urmp_contracts.skills import Skill
from urmp_contracts.target_snapshot import SnapshotEntry
from urmp_control.engines.reconcile import classify, source_asks
from urmp_control.engines.snapshot import snapshot_entries

pytestmark = pytest.mark.unit

# Doc 10, 9.2's classes (ADR-056), on the target skills of the pack and doc 10, 9.1's planted cases.
SKILLS: dict[str, Skill] = {
    s.front_matter.entity: s for s in PACK.skills.values() if s.front_matter.provider == "github"
}


def found(entity: str, *items: dict[str, Any]) -> list[SnapshotEntry]:
    skill = SKILLS[entity]
    assert skill.front_matter.similarity is not None
    return snapshot_entries(skill.ref, entity, list(items), skill.front_matter.similarity)


def team(slug: str, *members: str, **changes: Any) -> dict[str, Any]:
    base = {"slug": slug, "name": slug, "id": 1, "parent": None, "privacy": "closed",
            "members": [{"login": m, "role": "member"} for m in members], "repos": []}  # fmt: skip
    return {**base, **changes}


def repo(name: str, **changes: Any) -> dict[str, Any]:
    base = {"name": name, "id": 1, "visibility": "private", "archived": False,
            "default_branch": "main", "empty": True,
            "custom_properties": {"ado_project": "P"}}  # fmt: skip
    return {**base, **changes}


def ruleset(name: str, repository: str, **changes: Any) -> dict[str, Any]:
    base = {"id": 1, "name": name, "repository": repository, "source_type": "Repository",
            "target": "branch", "enforcement": "active", "bypass_actors": [],
            "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
            "rules": [{"type": "deletion", "parameters": None}]}  # fmt: skip
    return {**base, **changes}


PROPERTY = {"org": "contoso-target", "property_name": "ado_project",
            "value_type": "single_select", "required": False, "default_value": None,
            "description": "ADO project", "allowed_values": ["Checkout", "Payments"],
            "values_editable_by": "org_actors"}  # fmt: skip


def desired(entity: str, item: dict[str, Any]) -> DesiredObject:
    return DesiredObject(entity=entity, item=item, sources=(f"ent:t:azure-devops:p:{entity}:x",))


def one(items: list[ReconcileItem], label: str) -> ReconcileItem:
    (item,) = [i for i in items if i.label == label]
    return item


def test_an_object_not_found_by_its_key_is_absent_and_created() -> None:
    (item,) = classify([desired("identity.team", team("payments-leads"))], [], SKILLS)
    assert (item.classification, item.action, item.label) == (
        "absent", "create", "identity.team:payments-leads",
    )  # fmt: skip


def test_an_equal_object_is_identical_and_skipped() -> None:
    items = classify(
        [desired("code.repo", repo("api"))], found("code.repo", repo("api", id=9)), SKILLS
    )
    assert (items[0].classification, items[0].action) == ("identical", "skip")


def test_a_superset_of_values_is_equivalent_with_a_note() -> None:
    wider = {**PROPERTY, "allowed_values": ["Checkout", "Payments", "Data"]}
    (item,) = classify(
        [desired("governance.custom-property", PROPERTY)],
        found("governance.custom-property", wider),
        SKILLS,
    )
    assert (item.classification, item.action) == ("equivalent", "skip")
    assert item.detail == "allowed_values: superset (extra: Data)"


def test_a_found_team_that_is_not_ours_and_differs_is_a_conflict_with_doc_options() -> None:
    planted = team("payments", "owner-gh", id=7)
    wanted = [desired("identity.team", team("payments"))]
    (item,) = classify(wanted, found("identity.team", planted), SKILLS)
    assert (item.classification, item.action) == ("conflict", "decide")
    assert item.options == ("rename_ours", "merge_members", "adopt_existing")
    assert item.default == "rename_ours"
    assert item.detail == "members: 1 only on GitHub, 0 only desired"


def test_a_non_empty_repository_is_a_conflict_whose_delete_needs_a_reason() -> None:
    planted = repo("common-lib", empty=False, custom_properties={})
    (item,) = classify([desired("code.repo", repo("common-lib"))], found("code.repo", planted),
                       SKILLS)  # fmt: skip
    assert item.classification == "conflict"
    assert item.needs_reason == ("delete_existing",)
    assert "empty: GitHub false, desired true" in str(item.detail)


def test_our_ruleset_that_differs_is_drift_reapplied_by_default() -> None:
    edited = ruleset("[urmp] main", "api", enforcement="evaluate")
    (item,) = classify([desired("code.ruleset", ruleset("[urmp] main", "api"))],
                       found("code.ruleset", edited), SKILLS)  # fmt: skip
    assert (item.classification, item.options, item.default) == (
        "drift", ("reapply", "adopt"), "reapply",
    )  # fmt: skip
    assert item.detail == "enforcement: GitHub evaluate, desired active"


# Doc 10, 12.3 (ADR-069): an object an earlier approved plan of this tenant created is ours,
# though it bears no marker: after a partial execution, a re-plan reapplies it, never renames it.
def test_a_team_an_earlier_execution_created_is_drift_not_a_conflict() -> None:
    created = team("payments")
    existing = team("payments", id=7)
    wanted = [desired("identity.team", team("payments", repos=[{"name": "api", "role": "write"}]))]
    (item,) = classify(wanted, found("identity.team", existing), SKILLS,
                       created=[("identity.team", created)])  # fmt: skip
    assert (item.classification, item.default) == ("drift", "reapply")


def test_a_team_someone_else_made_is_still_a_conflict() -> None:
    wanted = [desired("identity.team", team("payments", repos=[{"name": "api", "role": "write"}]))]
    (item,) = classify(wanted, found("identity.team", team("payments", id=7)), SKILLS,
                       created=[("identity.team", team("platform"))])  # fmt: skip
    assert item.classification == "conflict"


def test_a_created_object_nothing_desired_matches_is_an_orphan() -> None:
    (orphan,) = classify([], found("identity.team", team("old-team", id=9)), SKILLS,
                         created=[("identity.team", team("old-team"))])  # fmt: skip
    assert (orphan.classification, orphan.action) == ("orphan", "report")
    assert orphan.detail == "ours: an earlier plan created it; nothing desired matches it"


# A team renamed by an earlier plan (payments-ado, as a conflict's default renames it) is still the
# desired payments team's, not an orphan: the next plan renames it again into the same team.
def test_our_renamed_copy_of_a_desired_object_is_not_an_orphan() -> None:
    planted = team("payments", "owner-gh", id=7)
    renamed = team("payments-ado", id=8)
    wanted = [desired("identity.team", team("payments"))]
    items = classify(wanted, found("identity.team", planted, renamed), SKILLS,
                     created=[("identity.team", team("payments-ado"))])  # fmt: skip
    assert [i.classification for i in items] == ["conflict"]


# A rename an earlier plan made is written into what refers to it before comparing (ADR-069): a
# child of payments, which a conflict renamed to payments-ado, is not reported as changed.
def test_a_child_of_a_team_renamed_earlier_is_compared_under_the_new_name() -> None:
    planted = team("payments", "owner-gh", id=7)
    renamed = team("payments-ado", id=8)
    child = team("payments-leads", id=9, parent="payments-ado")
    wanted = [desired("identity.team", team("payments")),
              desired("identity.team", team("payments-leads", parent="payments"))]  # fmt: skip
    made = [
        ("identity.team", team("payments-ado")),
        ("identity.team", team("payments-leads", parent="payments-ado")),
    ]
    items = classify(wanted, found("identity.team", planted, renamed, child), SKILLS,
                     created=made)  # fmt: skip
    by_label = {i.label: i.classification for i in items}
    assert by_label == {"identity.team:payments": "conflict",
                        "identity.team:payments-leads": "identical"}  # fmt: skip


def test_a_team_granted_a_repository_renamed_earlier_is_compared_under_the_new_name() -> None:
    def granted(name: str) -> dict[str, Any]:
        return team("checkout", repos=[{"name": name, "role": "push"}])

    wanted = [desired("code.repo", repo("common-lib")),
              desired("identity.team", granted("common-lib"))]  # fmt: skip
    snapshot = [*found("code.repo", repo("common-lib", empty=False), repo("common-lib-ado")),
                *found("identity.team", granted("common-lib-ado"))]  # fmt: skip
    items = classify(wanted, snapshot, SKILLS, created=[("code.repo", repo("common-lib-ado"))])
    assert one(items, "identity.team:checkout").classification == "identical"


def test_our_object_nothing_desired_matches_is_an_orphan_never_deleted() -> None:
    planted = ruleset("[urmp] main-protection", "urmp-drift-test")
    other = ruleset("someone else's", "urmp-drift-test", target="tag")
    items = classify([], found("code.ruleset", planted, other), SKILLS)
    (orphan,) = items
    assert (orphan.classification, orphan.action) == ("orphan", "report")
    assert orphan.label.startswith("code.ruleset:urmp-drift-test/branch")


def test_items_keep_their_desired_sources() -> None:
    (item,) = classify([desired("code.repo", repo("api"))], [], SKILLS)
    assert item.sources == ("ent:t:azure-devops:p:code.repo:x",)


def test_two_desired_objects_with_one_key_are_numbered_like_the_snapshot() -> None:
    items = classify(
        [desired("code.repo", repo("api")), desired("code.repo", repo("api", archived=True))],
        [], SKILLS,
    )  # fmt: skip
    assert sorted(i.key for i in items) == ['["api"]', '["api"]#2']


# Doc 10, 12.3 (ADR-070): a repository disabled in ADO and not on GitHub yet is a choice for a
# human; one already there, or one not disabled, is not.
def test_a_disabled_source_not_on_the_target_is_asked_about() -> None:
    wanted = [desired("code.repo", repo("legacy", archived=True)),
              desired("code.repo", repo("api")),
              desired("code.repo", repo("old", archived=True))]  # fmt: skip
    items = classify(wanted, found("code.repo", repo("old", archived=True)), SKILLS)
    (ask,) = source_asks(wanted, items, SKILLS)
    assert (ask.label, ask.default, ask.options) == (
        "code.repo:legacy", "metadata_only", ("metadata_only", "enable_import"),
    )  # fmt: skip
    assert ask.needs_reason == ("enable_import",)
    assert ask.sources == wanted[0].sources
