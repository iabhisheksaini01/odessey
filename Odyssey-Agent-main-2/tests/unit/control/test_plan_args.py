from typing import Any

import pytest
from pydantic import JsonValue
from repo_layout import SKILLS_DIR
from urmp_contracts.org_dag import PlannedOp
from urmp_contracts.skill_pack import load_skill_pack
from urmp_contracts.tools.ado import SourceRepoState
from urmp_contracts.tools.github import (
    CodeownersFile,
    CollaboratorGrant,
    CustomProperty,
    InviteRequest,
    IssueTypeState,
    LfsPush,
    MannequinClaim,
    PlaceholderRepo,
    RepoImport,
    RepoRef,
    RepoSettings,
    RulesetRef,
    RulesetState,
    TeamRepoGrants,
    TeamState,
)
from urmp_control.plan_args import BUILDERS, ArgsUnavailableError, PlanFacts, plan_args

pytestmark = pytest.mark.unit

# Doc 10, 10.3 (ADR-059): each planned operation's tool arguments come from its desired object
# and the run's records; what cannot be built is a reason, not a call.
ORG = "contoso-mig"
REPO_ID = "ado:repository:0f9a"
FACTS = PlanFacts(
    org=ORG,
    source_org="contoso-source",
    repositories={REPO_ID: {"id": REPO_ID, "project": "Payments", "name": "legacy-billing",
                            "is_disabled": True, "size_bytes": 2048}},
    identities={"ado:identity:7": {"email": "kim@example.invalid"}, "ado:identity:8": {}},
)  # fmt: skip


def op(entity: str, kind: str, target: str, item: dict[str, JsonValue], **more: Any) -> PlannedOp:
    return PlannedOp(operation_id="op:run_0007:0000000000000001", kind=kind, entity=entity,
                     target=target, level=3, order=1, item=item, **more)  # fmt: skip


def test_a_team_put_carries_its_parent_and_members() -> None:
    item: dict[str, JsonValue] = {"slug": "payments-devs", "name": "payments-devs", "id": None,
            "parent": "payments", "privacy": "closed",
            "members": [{"login": "kim", "role": "member"}], "repos": []}  # fmt: skip
    args = plan_args("github.teams.put", op("identity.team", "create", "payments-devs", item),
                     FACTS)  # fmt: skip
    assert isinstance(args, TeamState)
    assert (args.org, args.slug, args.parent) == (ORG, "payments-devs", "payments")
    assert [m.login for m in args.members] == ["kim"]


def test_a_team_grant_carries_its_repositories() -> None:
    item: dict[str, JsonValue] = {
        "slug": "payments-devs",
        "repos": [{"name": "payments-api", "role": "push"}],
    }
    args = plan_args("github.teams.grant_repos",
                     op("identity.team", "grant_repos", "payments-devs", item), FACTS)  # fmt: skip
    assert isinstance(args, TeamRepoGrants)
    assert [(r.name, r.role) for r in args.repos] == [("payments-api", "push")]


def test_an_import_takes_its_source_facts_from_the_repository_record() -> None:
    planned = op("code.repo", "create", "legacy-billing", {"visibility": "private"},
                 sources=(REPO_ID,))  # fmt: skip
    args = plan_args("bulk.gei.migrate_repo", planned, FACTS)
    assert isinstance(args, RepoImport)
    assert (args.source_project, args.source_repository) == ("Payments", "legacy-billing")
    assert (args.source_disabled, args.source_size_bytes) == (True, 2048)
    assert args.source_org == "contoso-source"


def test_an_import_without_the_runs_source_org_is_unavailable() -> None:
    planned = op("code.repo", "create", "legacy-billing", {}, sources=(REPO_ID,))
    facts = PlanFacts(org=ORG, repositories=FACTS.repositories)
    with pytest.raises(ArgsUnavailableError, match="no source organization"):
        plan_args("bulk.gei.migrate_repo", planned, facts)


def test_an_import_without_its_source_record_is_unavailable() -> None:
    planned = op("code.repo", "create", "ghost", {}, sources=("ado:repository:none",))
    with pytest.raises(ArgsUnavailableError, match="no single source repository record"):
        plan_args("bulk.gei.migrate_repo", planned, FACTS)


def test_an_import_from_two_source_records_is_unavailable() -> None:
    second = "ado:repository:1a2b"
    records = {**FACTS.repositories, second: {"project": "Payments", "name": "copy"}}
    facts = PlanFacts(org=ORG, source_org="contoso-source", repositories=records)
    planned = op("code.repo", "create", "legacy-billing", {}, sources=(REPO_ID, second))
    with pytest.raises(ArgsUnavailableError, match="no single source repository record"):
        plan_args("bulk.gei.migrate_repo", planned, facts)


def test_a_repository_delete_names_the_target() -> None:
    args = plan_args("github.repos.delete", op("code.repo", "delete", "common-lib", {}), FACTS)
    assert args == RepoRef(org=ORG, repo="common-lib")


def test_a_repository_ruleset_is_scoped_to_its_repository_with_bypass_teams() -> None:
    item: dict[str, JsonValue] = {
        "name": "[urmp] main", "repository": "payments-api", "target": "branch",
        "enforcement": "active", "conditions": {"ref_name": {"include": ["main"], "exclude": []}},
        "rules": [{"type": "deletion", "parameters": None}],
        "bypass_actors": [{"actor_id": None, "actor_type": "Team", "bypass_mode": "always",
                           "team": "release"}],
    }  # fmt: skip
    args = plan_args("github.rulesets.put", op("code.ruleset", "create", "[urmp] main", item),
                     FACTS)  # fmt: skip
    assert isinstance(args, RulesetState)
    assert (args.scope, args.bypass_teams) == ("payments-api", ("release",))


# The DAG names a ruleset's target <repository or org>/<name>; the delete names the ruleset by
# its own name (ADR-067: a delete that named the target found nothing and did nothing).
def test_an_org_ruleset_delete_is_scoped_to_the_org() -> None:
    planned = op("code.ruleset", "delete", "org/[urmp] tags",
                 {"repository": None, "name": "[urmp] tags"})  # fmt: skip
    assert plan_args("github.rulesets.delete", planned, FACTS) == RulesetRef(
        org=ORG, scope="org", name="[urmp] tags"
    )


def test_a_repository_ruleset_delete_names_the_ruleset_not_the_target() -> None:
    planned = op("code.ruleset", "create", "payments-api/[urmp] main",
                 {"repository": "payments-api", "name": "[urmp] main"})  # fmt: skip
    assert plan_args("github.rulesets.delete", planned, FACTS) == RulesetRef(
        org=ORG, scope="payments-api", name="[urmp] main"
    )


def test_a_property_put_targets_the_plan_org() -> None:
    item: dict[str, JsonValue] = {"org": "elsewhere", "property_name": "ado_project",
            "value_type": "single_select", "required": False, "default_value": None,
            "description": None, "allowed_values": ["Payments"],
            "values_editable_by": None}  # fmt: skip
    planned = op("governance.custom-property", "create", "ado_project", item)
    args = plan_args("github.custom_properties.put", planned, FACTS)
    assert isinstance(args, CustomProperty)
    assert args.org == ORG


def test_an_email_invite_reads_the_address_from_the_identity_record() -> None:
    item: dict[str, JsonValue] = {
        "identity_id": "ado:identity:7",
        "invite": "email",
        "github_login": None,
    }
    args = plan_args("github.orgs.invite", op("identity.invitation", "invite", "x", item), FACTS)
    assert args == InviteRequest(org=ORG, email="kim@example.invalid")


def test_an_invite_carries_the_teams_the_plan_gives_it() -> None:
    item: dict[str, JsonValue] = {
        "identity_id": "ado:identity:7", "invite": "email", "github_login": None,
        "teams": ["payments", "payments-leads"],
    }  # fmt: skip
    args = plan_args("github.orgs.invite", op("identity.invitation", "invite", "x", item), FACTS)
    assert isinstance(args, InviteRequest)
    assert args.teams == ("payments", "payments-leads")


def test_an_email_invite_without_an_address_is_unavailable() -> None:
    item: dict[str, JsonValue] = {
        "identity_id": "ado:identity:8",
        "invite": "email",
        "github_login": None,
    }
    with pytest.raises(ArgsUnavailableError, match="no address"):
        plan_args("github.orgs.invite", op("identity.invitation", "invite", "x", item), FACTS)


def test_a_desired_object_that_breaks_the_tool_contract_is_unavailable() -> None:
    item: dict[str, JsonValue] = {"slug": "Not A Slug"}
    with pytest.raises(ArgsUnavailableError, match=r"does not fit github.teams.put \(slug\)"):
        plan_args("github.teams.put", op("identity.team", "create", "x", item), FACTS)


def test_a_tool_without_a_builder_is_unavailable() -> None:
    with pytest.raises(ArgsUnavailableError, match="no argument builder"):
        plan_args("github.repos.archive", op("code.repo", "archive", "x", {}), FACTS)


def test_every_operation_tool_of_the_pack_has_a_builder() -> None:
    pack = load_skill_pack(SKILLS_DIR)
    tools = {
        tool
        for skill in pack.skills.values()
        if skill.front_matter.operations is not None
        for tool in skill.front_matter.operations.tools.values()
    }
    assert tools <= set(BUILDERS)


def test_an_issue_type_put_targets_the_plan_org() -> None:
    item: dict[str, JsonValue] = {"id": None, "name": "Incident", "color": "red",
                                  "is_enabled": True}  # fmt: skip
    planned = op("work-tracking.issue-type", "create", "Incident", item)
    args = plan_args("github.issue_types.put", planned, FACTS)
    assert args == IssueTypeState(org=ORG, name="Incident", color="red", is_enabled=True)


# ADR-070: the settings after an import, and the LFS push.
def test_archive_sets_archived_alone() -> None:
    args = plan_args("github.repos.update", op("code.repo", "archive", "legacy-billing", {}), FACTS)
    assert args == RepoSettings(org=ORG, repo="legacy-billing", archived=True)


def test_the_default_branch_comes_from_the_desired_repository() -> None:
    planned = op("code.repo", "set_default_branch", "payments-api", {"default_branch": "develop"})
    args = plan_args("github.repos.update", planned, FACTS)
    assert args == RepoSettings(org=ORG, repo="payments-api", default_branch="develop")


def test_a_default_branch_setting_without_a_branch_is_unavailable() -> None:
    with pytest.raises(ArgsUnavailableError, match="no default branch"):
        plan_args("github.repos.update", op("code.repo", "set_default_branch", "x", {}), FACTS)


def test_an_lfs_push_names_its_source_repository() -> None:
    planned = op("code.repo", "push_lfs", "legacy-billing", {}, sources=(REPO_ID,))
    args = plan_args("bulk.lfs.push", planned, FACTS)
    wanted = LfsPush(org=ORG, repo="legacy-billing", source_org="contoso-source",
                     source_project="Payments", source_repository="legacy-billing")  # fmt: skip
    assert args == wanted


def test_a_placeholder_names_its_ado_source() -> None:
    planned = op("code.repo", "create_placeholder", "legacy-billing", {}, sources=(REPO_ID,))
    args = plan_args("github.repos.create_placeholder", planned, FACTS)
    assert isinstance(args, PlaceholderRepo)
    assert (args.source_org, args.source_project, args.source_repository) == (
        "contoso-source", "Payments", "legacy-billing",
    )  # fmt: skip


@pytest.mark.parametrize(("kind", "disabled"), [("enable_source", False), ("disable_source", True)])
def test_the_source_is_enabled_before_and_disabled_after(kind: str, disabled: bool) -> None:
    args = plan_args("ado.git.set_disabled", op("code.repo", kind, "legacy-billing", {},
                                                sources=(REPO_ID,)), FACTS)  # fmt: skip
    assert args == SourceRepoState(project="Payments", repository="legacy-billing",
                                   disabled=disabled)  # fmt: skip


def test_an_import_of_a_source_the_plan_enables_is_not_blocked_as_disabled() -> None:
    planned = op("code.repo", "create", "legacy-billing", {"enable_source": True},
                 sources=(REPO_ID,))  # fmt: skip
    args = plan_args("bulk.gei.migrate_repo", planned, FACTS)
    assert isinstance(args, RepoImport)
    assert args.source_disabled is False


# ADR-071: the repository comes from the item, where a rename was written.
def test_a_collaborator_grant_names_the_person_and_permission() -> None:
    item: dict[str, JsonValue] = {"repository": "cart-service-ado", "login": "dev-gh",
                                  "permission": "push"}  # fmt: skip
    args = plan_args("github.repos.add_collaborator",
                     op("code.collaborator", "create", "x", item), FACTS)  # fmt: skip
    assert args == CollaboratorGrant(org=ORG, repo="cart-service-ado", login="dev-gh",
                                     permission="push")  # fmt: skip


def test_a_codeowners_file_carries_its_lines() -> None:
    item: dict[str, JsonValue] = {"repository": "payments-api", "lines": ["# h", "/src/ @t"]}
    args = plan_args("github.codeowners.propose", op("code.codeowners", "create", "x", item), FACTS)
    assert args == CodeownersFile(org=ORG, repo="payments-api", lines=("# h", "/src/ @t"))


def test_a_rulesets_pull_request_bypass_comes_from_the_actors_mode() -> None:
    item: dict[str, JsonValue] = {
        "name": "[urmp] main", "repository": "payments-api", "target": "branch",
        "enforcement": "active", "conditions": {}, "rules": [{"type": "deletion"}],
        "bypass_actors": [
            {"actor_id": None, "actor_type": "Team", "bypass_mode": "pull_request", "team": "a"},
            {"actor_id": None, "actor_type": "Team", "bypass_mode": "always", "team": "b"},
        ],
    }  # fmt: skip
    args = plan_args("github.rulesets.put", op("code.ruleset", "create", "x", item), FACTS)
    assert isinstance(args, RulesetState)
    assert (args.bypass_teams, args.pull_request_bypass) == (("a", "b"), ("a",))


def test_a_mannequin_claim_names_the_address_hash_and_the_account() -> None:
    item: dict[str, JsonValue] = {"email_sha256": "sha256:" + "a" * 64, "login": "dev-gh"}
    args = plan_args("bulk.gei.reclaim_mannequin", op("identity.mannequin", "create", "x", item),
                     FACTS)  # fmt: skip
    assert args == MannequinClaim(org=ORG, email_sha256="sha256:" + "a" * 64, login="dev-gh")
