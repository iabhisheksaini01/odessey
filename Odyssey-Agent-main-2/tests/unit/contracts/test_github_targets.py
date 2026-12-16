from typing import Any

import pytest
from pydantic import ValidationError
from urmp_contracts.targets.github import RepoFragment, RulesetFragment, TeamFragment

pytestmark = pytest.mark.unit

BRANCH: dict[str, Any] = {
    "level": "repository",
    "repository": "repo-a",
    "target": "branch",
    "enforcement": "active",
    "conditions": {"ref_name": {"include": ["refs/heads/main"]}},
    "rules": [{"type": "pull_request", "parameters": {"required_approving_review_count": 2}}],
}


def rejects(match: str, **changes: Any) -> None:
    with pytest.raises(ValidationError, match=match):
        RulesetFragment.model_validate({**BRANCH, **changes})


def test_branch_fragment_validates() -> None:
    assert RulesetFragment.model_validate(BRANCH).rules[0].type == "pull_request"


def test_fragment_must_set_something() -> None:
    rejects("needs rules, repo_settings or codeowners_lines", rules=[])


def test_repo_settings_alone_need_no_ruleset_fields() -> None:
    fragment = {"repo_settings": {"secret_scanning_push_protection": "enabled"}}
    assert RulesetFragment.model_validate(fragment).rules == ()


@pytest.mark.parametrize("missing", ["level", "target", "enforcement"])
def test_rules_need_level_target_and_enforcement(missing: str) -> None:
    rejects("needs level, target and enforcement", **{missing: None})


def test_repository_level_needs_a_repository() -> None:
    rejects("needs repository", repository=None)


def test_project_repositories_level_needs_a_project() -> None:
    rejects("needs project", level="project_repositories", repository=None)


def test_org_level_needs_a_repository_property_condition() -> None:
    rejects("repository_property", level="org", repository=None)


def test_org_level_with_a_property_condition_validates() -> None:
    conditions = {
        "ref_name": {"include": ["refs/heads/main"]},
        "repository_property": {
            "include": [{"name": "property-a", "property_values": ["project-a"]}]
        },
    }
    RulesetFragment.model_validate({**BRANCH, "level": "org", "conditions": conditions})


def test_branch_ruleset_needs_a_ref_condition() -> None:
    rejects("ref_name condition", conditions=None)


def test_push_rules_cannot_go_in_a_branch_ruleset() -> None:
    rules = [{"type": "max_file_size", "parameters": {"max_file_size": 25}}]
    rejects("branch rulesets cannot hold: max_file_size", rules=rules)


def test_branch_rules_cannot_go_in_a_push_ruleset() -> None:
    rejects("push rulesets cannot hold: pull_request", target="push", conditions=None)


def test_push_fragment_validates_without_ref_conditions() -> None:
    rules = [{"type": "max_file_size", "parameters": {"max_file_size": 25}}]
    RulesetFragment.model_validate({**BRANCH, "target": "push", "conditions": None, "rules": rules})


@pytest.mark.parametrize("size", [0, 101])
def test_max_file_size_is_github_range_in_mib(size: int) -> None:
    rules = [{"type": "max_file_size", "parameters": {"max_file_size": size}}]
    rejects("max_file_size", target="push", conditions=None, rules=rules)


def test_more_than_ten_required_approvals_is_rejected() -> None:
    rules = [{"type": "pull_request", "parameters": {"required_approving_review_count": 11}}]
    rejects("required_approving_review_count", rules=rules)


def test_unknown_parameter_is_rejected() -> None:
    rules = [{"type": "pull_request", "parameters": {"required_reviewers": 2}}]
    rejects("required_reviewers", rules=rules)


# Doc 10, 9.2 (ADR-056): branch protection compiled from effective access, teams and repositories.
@pytest.mark.parametrize("kind", ["non_fast_forward", "creation", "update"])
def test_access_rules_are_branch_rules_with_their_bypass_teams(kind: str) -> None:
    fragment = RulesetFragment.model_validate(
        {**BRANCH, "rules": [{"type": kind}], "bypass_teams": ["payments-leads", None]}
    )
    assert fragment.rules[0].type == kind
    assert fragment.bypass_teams == ("payments-leads", None)


def test_a_team_fragment_is_named_by_its_slug() -> None:
    team = TeamFragment.model_validate({"slug": "payments-leads", "privacy": "closed"})
    assert (team.slug, team.name) == ("payments-leads", "payments-leads")


def test_a_team_slug_is_lowercase_words() -> None:
    with pytest.raises(ValidationError):
        TeamFragment.model_validate({"slug": "Payments Leads"})


def test_a_repo_fragment_names_its_project_and_default_branch() -> None:
    repo = RepoFragment.model_validate(
        {"name": "payments-api", "project": "Payments", "default_branch": "develop"}
    )
    assert (repo.visibility, repo.archived) == ("private", False)
