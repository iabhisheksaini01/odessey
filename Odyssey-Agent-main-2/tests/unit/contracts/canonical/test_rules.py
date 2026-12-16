from typing import Any

import pytest
from canonical_examples import ACE, EXAMPLES, SHA, USER
from pydantic import ValidationError
from urmp_contracts.canonical.access import AccessControlEntry
from urmp_contracts.canonical.catalog import CATALOG
from urmp_contracts.canonical.code import PolicyIR, UnmappedRule
from urmp_contracts.canonical.entity import MAX_SAMPLE, ResourceRef
from urmp_contracts.canonical.project import TeamSettings, Weekday

pytestmark = pytest.mark.unit


def build(entity: str, /, **changes: Any) -> Any:
    return CATALOG[entity].model_validate({**EXAMPLES[entity], **changes})


def rejects(entity: str, match: str, /, **changes: Any) -> None:
    with pytest.raises(ValidationError, match=match):
        build(entity, **changes)


class TestIdentity:
    def test_no_account_author_needs_an_email(self) -> None:
        rejects(
            "identity",
            "need an email",
            kind="no_account_author",
            email=None,
            principal_name=None,
            directory_id=None,
        )

    def test_no_account_author_has_no_account_fields(self) -> None:
        rejects("identity", "no account fields", kind="no_account_author")

    def test_no_account_author_with_only_an_email_is_valid(self) -> None:
        author = build("identity", kind="no_account_author", principal_name=None, directory_id=None)
        assert author.email == "priya@contoso.example"

    @pytest.mark.parametrize("kind", ["member", "guest", "service_account", "inactive"])
    def test_account_identities_need_a_principal_name(self, kind: str) -> None:
        rejects("identity", "need a principal_name", kind=kind, principal_name=None)


class TestGroup:
    def test_org_level_group_has_no_project(self) -> None:
        rejects("group", "org-level group", well_known="collection_administrators")

    def test_project_level_group_needs_a_project(self) -> None:
        rejects("group", "needs a project", project=None)

    def test_custom_group_may_be_org_scoped(self) -> None:
        assert build("group", well_known=None, project=None).project is None


def test_group_cannot_be_member_of_itself() -> None:
    rejects("membership", "member of itself", member=EXAMPLES["membership"]["group"])


class TestResourceRef:
    @pytest.mark.parametrize(
        "resource",
        [
            {"kind": "org", "project": "Payments"},
            {"kind": "project"},
            {"kind": "repository", "project": "Payments"},
            {"kind": "repository", "project": "P", "repository": "r", "ref": "refs/heads/main"},
            {"kind": "branch", "project": "P", "repository": "r"},
        ],
    )
    def test_fields_must_match_kind(self, resource: dict[str, str]) -> None:
        with pytest.raises(ValidationError, match="resources carry exactly"):
            ResourceRef.model_validate(resource)

    @pytest.mark.parametrize("ref", ["main", "heads/main", "refs/pull/1"])
    def test_ref_must_be_a_full_branch_or_tag_ref(self, ref: str) -> None:
        with pytest.raises(ValidationError, match="ref"):
            ResourceRef.model_validate(
                {"kind": "branch", "project": "P", "repository": "r", "ref": ref}
            )


class TestAccessControlEntry:
    def test_permission_cannot_be_both_allowed_and_denied(self) -> None:
        rejects("access_control_entry", "both allowed and denied", deny=["read"])

    def test_entry_needs_some_permission(self) -> None:
        rejects("access_control_entry", "needs allow or deny", allow=[], deny=[])

    def test_permissions_serialize_sorted_and_unique(self) -> None:
        entry = build("access_control_entry", allow=["read", "contribute", "read"])
        assert entry.model_dump(mode="json")["allow"] == ["contribute", "read"]

    def test_serialization_does_not_depend_on_input_order(self) -> None:
        a = build("access_control_entry", allow=["read", "create_tag", "contribute"])
        b = build("access_control_entry", allow=["contribute", "read", "create_tag"])
        assert a.model_dump_json() == b.model_dump_json()

    def test_unknown_permission_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="allow"):
            AccessControlEntry.model_validate(
                {**EXAMPLES["access_control_entry"], "allow": ["delete_everything"]}
            )


class TestEffectiveAccess:
    def test_is_computed_per_identity(self) -> None:
        rejects("effective_access", "per identity", subject={"kind": "group", "id": USER})

    def test_granted_permissions_need_sources(self) -> None:
        rejects("effective_access", "need the entries", sources=[])

    def test_nothing_granted_needs_no_sources(self) -> None:
        assert build("effective_access", granted=[], sources=[]).granted == ()


class TestGrants:
    def test_access_grant_needs_what_it_was_derived_from(self) -> None:
        rejects("access_grant", "derived_from", derived_from=[])

    def test_access_grant_cannot_target_a_branch(self) -> None:
        branch = {**EXAMPLES["bypass_grant"]["resource"]}
        rejects("access_grant", "project or a repository", resource=branch)

    def test_bypass_grant_cannot_target_a_project(self) -> None:
        rejects(
            "bypass_grant", "repository or a branch", resource={"kind": "project", "project": "P"}
        )

    def test_derived_from_serializes_sorted_and_unique(self) -> None:
        other = "ent:contoso-poc:ado:Payments:access_control_entry:aaa"
        grant = build("access_grant", derived_from=[ACE, other, ACE])
        assert grant.derived_from == (ACE, other)


class TestProjectStructure:
    def test_area_path_must_start_with_the_project(self) -> None:
        rejects("area_node", "start with the project", path="Checkout\\Billing")

    def test_iteration_path_must_start_with_the_project(self) -> None:
        rejects("iteration", "start with the project", path="Checkout\\Sprint 1")

    def test_iteration_needs_both_dates_or_neither(self) -> None:
        rejects("iteration", "both start_date and finish_date", finish_date=None)

    def test_iteration_without_dates_is_valid(self) -> None:
        assert build("iteration", start_date=None, finish_date=None).start_date is None

    def test_iteration_cannot_finish_before_it_starts(self) -> None:
        rejects("iteration", "cannot be before", finish_date="2026-11-01")

    @pytest.mark.parametrize("path", ["Payments\\", "\\Payments", "Payments\\\\Sprint"])
    def test_classification_path_has_no_empty_segments(self, path: str) -> None:
        rejects("area_node", "path", path=path)

    def test_working_days_serialize_in_week_order(self) -> None:
        settings = TeamSettings.model_validate(
            {**EXAMPLES["team_settings"], "working_days": ["friday", "monday", "friday"]}
        )
        assert settings.working_days == (Weekday.MONDAY, Weekday.FRIDAY)

    def test_team_needs_at_least_one_working_day(self) -> None:
        rejects("team_settings", "working_days", working_days=[])


class TestCode:
    def test_default_branch_must_be_a_branch(self) -> None:
        rejects("repository", "refs/heads/", default_branch="refs/tags/v1")

    def test_empty_repository_has_no_default_branch(self) -> None:
        assert build("repository", default_branch=None).default_branch is None

    def test_project_wiki_repository_is_its_own_purpose(self) -> None:
        wiki = build("repository", name="Payments.wiki", purpose="project_wiki")
        assert wiki.purpose == "project_wiki"

    def test_ref_counts_must_add_up(self) -> None:
        rejects("ref_set", "must equal count", tag_count=4)

    def test_sample_cannot_exceed_count(self) -> None:
        head = {"name": "refs/heads/main", "sha": SHA}
        rejects(
            "ref_set",
            "larger than count",
            count=0,
            branch_count=0,
            tag_count=0,
            artifact={**EXAMPLES["ref_set"]["artifact"], "records": 0},
            sample=[head],
        )

    def test_sample_is_capped(self) -> None:
        heads = [{"name": f"refs/heads/b{i}", "sha": SHA} for i in range(MAX_SAMPLE + 1)]
        rejects("ref_set", "sample", sample=heads)

    def test_artifact_records_must_match_count(self) -> None:
        rejects(
            "ref_set",
            "artifact.records",
            artifact={**EXAMPLES["ref_set"]["artifact"], "records": 8},
        )

    def test_ref_head_sha_must_be_a_full_git_sha(self) -> None:
        rejects("ref_set", "sha", sample=[{"name": "refs/heads/main", "sha": "abc123"}])

    def test_ref_head_name_cannot_be_a_wildcard(self) -> None:
        rejects("ref_set", "name", sample=[{"name": "refs/heads/release/*", "sha": SHA}])

    def test_pull_request_states_must_add_up(self) -> None:
        rejects("pull_request_set", "add up to count", by_state={"active": 1})

    def test_unmapped_rule_has_no_lowering(self) -> None:
        rejects(
            "policy",
            "no lowering",
            rule={"kind": "unmapped", "source_signature": "ado.policy.status:sonarcloud/qg"},
        )

    def test_unmapped_rule_without_lowering_is_valid(self) -> None:
        policy = PolicyIR.model_validate(
            {
                **EXAMPLES["policy"],
                "rule": {"kind": "unmapped", "source_signature": "ado.policy.status:sonar/qg"},
                "lowering": None,
            }
        )
        assert isinstance(policy.rule, UnmappedRule)

    def test_mapped_rule_needs_a_lowering(self) -> None:
        rejects("policy", "need a lowering", lowering=None)

    @pytest.mark.parametrize(
        "rule",
        [
            {"kind": "required_approvals", "count": 0},
            {"kind": "required_check", "name": ""},
            {"kind": "path_owners", "owners": [], "paths": ["/src/*"]},
            {"kind": "anything_goes"},
        ],
    )
    def test_rule_shape_is_validated_per_kind(self, rule: dict[str, Any]) -> None:
        rejects("policy", "rule", rule=rule)

    def test_policy_cannot_be_scoped_to_a_branch(self) -> None:
        branch = {**EXAMPLES["bypass_grant"]["resource"]}
        rejects("policy", "project or a repository", scope=branch)

    def test_push_policy_needs_a_restriction(self) -> None:
        rejects("push_policy", "at least one restriction", max_file_size_bytes=None)

    @pytest.mark.parametrize(
        "restriction",
        [
            {"block_secrets": True},
            {"blocked_paths": ["*.exe"]},
            {"max_path_length": 248},
            {"author_email_patterns": ["*@example.invalid"]},
        ],
    )
    def test_any_one_push_restriction_is_enough(self, restriction: dict[str, Any]) -> None:
        build("push_policy", max_file_size_bytes=None, **restriction)

    @pytest.mark.parametrize(
        "rule",
        [
            {
                "kind": "required_approvals",
                "count": 1,
                "reset_on_push": True,
                "reset_rejections_on_push": True,
                "author_vote_counts": True,
                "allow_rejections": True,
                "exclude_last_pusher_vote": True,
                "require_vote_on_latest_push": True,
                "require_vote_on_each_push": True,
            },
            {
                "kind": "required_check",
                "name": "ci",
                "producer": "ado-pipeline",
                "paths": ["/src/*"],
            },
            {"kind": "external_status", "genre": "sonarcloud", "name": "quality-gate"},
            {"kind": "external_status", "name": "quality-gate"},
            {"kind": "work_item_link"},
            {"kind": "allowed_merge_methods", "methods": ["squash"]},
            {"kind": "automatic_ai_review"},
            {"kind": "proof_of_presence"},
        ],
    )
    def test_every_policy_kind_validates(self, rule: dict[str, Any]) -> None:
        assert build("policy", rule=rule).rule.kind == rule["kind"]

    def test_merge_methods_serialize_sorted_and_unique(self) -> None:
        rule = {"kind": "allowed_merge_methods", "methods": ["squash", "merge", "squash"]}
        assert build("policy", rule=rule).rule.methods == ("merge", "squash")

    def test_merge_methods_cannot_be_empty(self) -> None:
        rejects("policy", "methods", rule={"kind": "allowed_merge_methods", "methods": []})

    def test_unknown_merge_method_is_rejected(self) -> None:
        rejects("policy", "methods", rule={"kind": "allowed_merge_methods", "methods": ["ff"]})

    def test_path_owners_default_to_every_path(self) -> None:
        owners = [{"kind": "identity", "id": USER}]
        rule = build("policy", rule={"kind": "path_owners", "owners": owners}).rule
        assert (rule.paths, rule.min_approvals) == (("*",), 1)

    def test_policy_may_target_the_default_branch(self) -> None:
        assert build("policy", ref_pattern="~default_branch").ref_pattern == "~default_branch"

    @pytest.mark.parametrize("ref", ["main", "~all", "refs/heads/"])
    def test_policy_ref_must_be_a_ref_or_the_default_branch(self, ref: str) -> None:
        rejects("policy", "ref_pattern", ref_pattern=ref)

    def test_policy_may_be_disabled(self) -> None:
        assert build("policy", enforcement="disabled").enforcement == "disabled"


# Doc 10, 8.4 (ADR-054): branch rules the access compiler derives, with who still bypasses.
@pytest.mark.parametrize("kind", ["restrict_updates", "restrict_creation", "block_force_push"])
def test_a_branch_rule_keeps_its_bypass_principals_sorted_and_unique(kind: str) -> None:
    a = {"kind": "group", "id": "ent:t:azure-devops:p:group:a"}
    b = {"kind": "identity", "id": "ent:t:azure-devops:aad:identity:b"}
    policy = build("policy", rule={"kind": kind, "bypass": [b, a, b]},
                   ref_pattern="refs/heads/release/1.0")  # fmt: skip
    assert isinstance(policy, PolicyIR)
    assert [(p.kind, p.id) for p in policy.rule.bypass] == [  # type: ignore[union-attr]
        ("group", a["id"]), ("identity", b["id"]),
    ]  # fmt: skip
