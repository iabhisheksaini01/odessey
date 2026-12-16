from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.ids import NonEmpty

# What canonical__github maps produce: one piece of desired GitHub state per canonical entity
# (ADR-025). Phase 9 groups fragments into rulesets per repository and ref. Field names follow
# GitHub's REST API for rulesets and repositories, so a fragment can be sent once grouped.

GitHubMergeMethod = Literal["merge", "squash", "rebase"]


class RulesetLevel(StrEnum):
    ORG = "org"
    REPOSITORY = "repository"
    # Every repository migrated from one ADO project, on plans without org rulesets.
    PROJECT_REPOSITORIES = "project_repositories"


class RulesetTarget(StrEnum):
    BRANCH = "branch"
    PUSH = "push"


class RulesetEnforcement(StrEnum):
    ACTIVE = "active"
    EVALUATE = "evaluate"
    DISABLED = "disabled"


class RefNameCondition(ContractModel):
    include: Annotated[tuple[NonEmpty, ...], Field(min_length=1)]
    exclude: tuple[NonEmpty, ...] = ()


class PropertyValues(ContractModel):
    name: NonEmpty
    property_values: Annotated[tuple[NonEmpty, ...], Field(min_length=1)]


class RepositoryPropertyCondition(ContractModel):
    include: Annotated[tuple[PropertyValues, ...], Field(min_length=1)]


class Conditions(ContractModel):
    ref_name: RefNameCondition | None = None
    repository_property: RepositoryPropertyCondition | None = None


# Fragments set only what their policy says; Phase 9 fills GitHub's other required parameters.
class PullRequestParameters(ContractModel):
    required_approving_review_count: Annotated[int, Field(ge=0, le=10)] | None = None
    dismiss_stale_reviews_on_push: bool | None = None
    require_code_owner_review: bool | None = None
    require_last_push_approval: bool | None = None
    required_review_thread_resolution: bool | None = None
    allowed_merge_methods: Annotated[tuple[GitHubMergeMethod, ...], Field(min_length=1)] | None = (
        None
    )


class StatusCheck(ContractModel):
    context: NonEmpty
    integration_id: int | None = None


class RequiredStatusChecksParameters(ContractModel):
    required_status_checks: Annotated[tuple[StatusCheck, ...], Field(min_length=1)]


class CopilotCodeReviewParameters(ContractModel):
    review_on_push: bool = False
    review_draft_pull_requests: bool = False


class MaxFileSizeParameters(ContractModel):
    max_file_size: Annotated[int, Field(ge=1, le=100)]  # MiB


class MaxFilePathLengthParameters(ContractModel):
    max_file_path_length: Annotated[int, Field(ge=1, le=32767)]


class FilePathRestrictionParameters(ContractModel):
    restricted_file_paths: Annotated[tuple[NonEmpty, ...], Field(min_length=1)]


class PullRequestRule(ContractModel):
    type: Literal["pull_request"] = "pull_request"
    parameters: PullRequestParameters


class RequiredStatusChecksRule(ContractModel):
    type: Literal["required_status_checks"] = "required_status_checks"
    parameters: RequiredStatusChecksParameters


class CopilotCodeReviewRule(ContractModel):
    type: Literal["copilot_code_review"] = "copilot_code_review"
    parameters: CopilotCodeReviewParameters = CopilotCodeReviewParameters()


class MaxFileSizeRule(ContractModel):
    type: Literal["max_file_size"] = "max_file_size"
    parameters: MaxFileSizeParameters


class MaxFilePathLengthRule(ContractModel):
    type: Literal["max_file_path_length"] = "max_file_path_length"
    parameters: MaxFilePathLengthParameters


class FilePathRestrictionRule(ContractModel):
    type: Literal["file_path_restriction"] = "file_path_restriction"
    parameters: FilePathRestrictionParameters


# Branch protection compiled from effective access (doc 10, 8.4 and 9.2; ADR-054, ADR-056).
class NonFastForwardRule(ContractModel):
    type: Literal["non_fast_forward"] = "non_fast_forward"


class CreationRule(ContractModel):
    type: Literal["creation"] = "creation"


class UpdateRule(ContractModel):
    type: Literal["update"] = "update"


RulesetRule = Annotated[
    PullRequestRule
    | RequiredStatusChecksRule
    | CopilotCodeReviewRule
    | MaxFileSizeRule
    | MaxFilePathLengthRule
    | FilePathRestrictionRule
    | NonFastForwardRule
    | CreationRule
    | UpdateRule,
    Field(discriminator="type"),
]
BRANCH_RULES = frozenset(
    {
        "pull_request",
        "required_status_checks",
        "copilot_code_review",
        "non_fast_forward",
        "creation",
        "update",
    }
)
PUSH_RULES = frozenset({"max_file_size", "max_file_path_length", "file_path_restriction"})


# Repository-wide settings; they apply to every branch, not only the policy's ref.
class RepoSettings(ContractModel):
    allow_merge_commit: bool | None = None
    allow_squash_merge: bool | None = None
    allow_rebase_merge: bool | None = None
    secret_scanning_push_protection: Literal["enabled"] | None = None


class RulesetFragment(ContractModel):
    level: RulesetLevel | None = None
    repository: NonEmpty | None = None
    project: NonEmpty | None = None
    target: RulesetTarget | None = None
    enforcement: RulesetEnforcement | None = None
    conditions: Conditions | None = None
    rules: tuple[RulesetRule, ...] = ()
    repo_settings: RepoSettings | None = None
    codeowners_lines: tuple[NonEmpty, ...] = ()
    # The teams that may bypass the rules, by slug. A person cannot bypass a GitHub ruleset, so a
    # person the source let bypass maps to None and is left out with a note.
    bypass_teams: tuple[NonEmpty | None, ...] = ()

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if not (self.rules or self.repo_settings or self.codeowners_lines):
            raise ValueError("a fragment needs rules, repo_settings or codeowners_lines")
        self._check_level()
        if self.rules:
            self._check_rules()
        return self

    def _check_level(self) -> None:
        conditions = self.conditions or Conditions()
        if self.level is RulesetLevel.REPOSITORY and self.repository is None:
            raise ValueError("a repository-level fragment needs repository")
        if self.level is RulesetLevel.PROJECT_REPOSITORIES and self.project is None:
            raise ValueError("a project_repositories fragment needs project")
        if self.level is RulesetLevel.ORG and conditions.repository_property is None:
            raise ValueError("an org-level fragment needs a repository_property condition")

    def _check_rules(self) -> None:
        if self.level is None or self.target is None or self.enforcement is None:
            raise ValueError("a fragment with rules needs level, target and enforcement")
        allowed = BRANCH_RULES if self.target is RulesetTarget.BRANCH else PUSH_RULES
        wrong = sorted({rule.type for rule in self.rules} - allowed)
        if wrong:
            raise ValueError(f"{self.target} rulesets cannot hold: {', '.join(wrong)}")
        if self.target is RulesetTarget.BRANCH and (
            self.conditions is None or self.conditions.ref_name is None
        ):
            raise ValueError("a branch ruleset needs a ref_name condition")


TeamSlug = Annotated[str, Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=255)]


# One team per canonical group (doc 10, 8.4 and 9.2; ADR-054, ADR-056). Its name is its slug, so
# GitHub derives the same slug from it.
# One organization issue type per ADO work item type name (doc 10, 12.3; ADR-069).
class IssueTypeFragment(ContractModel):
    name: Annotated[str, Field(min_length=1, max_length=255)]
    color: Literal["gray", "blue", "green", "yellow", "orange", "red", "pink", "purple"] | None = (
        None
    )
    is_enabled: bool = True


class TeamFragment(ContractModel):
    slug: TeamSlug
    privacy: Literal["closed", "secret"] = "closed"
    parent: TeamSlug | None = None

    @property
    def name(self) -> str:
        return self.slug


# One repository per canonical repository, imported by GitHub Enterprise Importer into a new,
# empty repository (doc 10, 9.2; ADR-056).
class RepoFragment(ContractModel):
    name: NonEmpty
    project: NonEmpty
    visibility: Literal["private", "internal", "public"] = "private"
    archived: bool = False
    default_branch: NonEmpty | None = None
    # The source keeps files in Git LFS, which GEI does not move (ADR-070).
    uses_lfs: bool = False
