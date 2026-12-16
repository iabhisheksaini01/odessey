from enum import StrEnum
from typing import Annotated, ClassVar, Literal, Self

from pydantic import AfterValidator, Field, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.canonical.entity import (
    CanonicalEntity,
    Domain,
    EntitySet,
    Lowering,
    Principal,
    RefName,
    RefPattern,
    ResourceKind,
    ResourceRef,
    sorted_unique,
)
from urmp_contracts.ids import EntityId, NonEmpty

GitSha = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
POLICY_SCOPES = frozenset({ResourceKind.PROJECT, ResourceKind.REPOSITORY})
# A full ref, a ref ending in /* (everything below it), or the repository's default branch.
PolicyRefPattern = RefPattern | Literal["~default_branch"]


class RepositoryPurpose(StrEnum):
    CODE = "code"
    PROJECT_WIKI = "project_wiki"


class Repository(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.CODE
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["repository"] = "repository"
    name: NonEmpty
    project: NonEmpty
    purpose: RepositoryPurpose = RepositoryPurpose.CODE
    default_branch: RefName | None = None
    is_disabled: bool = False
    is_fork: bool = False
    uses_lfs: bool = False
    size_bytes: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def _default_branch_is_a_branch(self) -> Self:
        if self.default_branch and not self.default_branch.startswith("refs/heads/"):
            raise ValueError("default_branch must be a refs/heads/ ref")
        return self


class RefHead(ContractModel):
    name: RefName
    sha: GitSha


class RefSet(EntitySet[RefHead]):
    domain: ClassVar[Domain] = Domain.CODE
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["ref_set"] = "ref_set"
    repository: EntityId
    branch_count: Annotated[int, Field(ge=0)]
    tag_count: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def _counts_add_up(self) -> Self:
        if self.branch_count + self.tag_count != self.count:
            raise ValueError("branch_count + tag_count must equal count")
        return self


class PullRequestState(StrEnum):
    ACTIVE = "active"
    COMPLETED = "completed"
    ABANDONED = "abandoned"


# No titles or descriptions: they are provider text and may carry prompt injection.
class PullRequestSummary(ContractModel):
    number: Annotated[int, Field(gt=0)]
    state: PullRequestState
    source_ref: RefName
    target_ref: RefName


class PullRequestSet(EntitySet[PullRequestSummary]):
    domain: ClassVar[Domain] = Domain.CODE
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["pull_request_set"] = "pull_request_set"
    repository: EntityId
    by_state: dict[PullRequestState, Annotated[int, Field(ge=0)]]

    @model_validator(mode="after")
    def _states_add_up(self) -> Self:
        if sum(self.by_state.values()) != self.count:
            raise ValueError("by_state counts must add up to count")
        return self


class RequiredApprovals(ContractModel):
    kind: Literal["required_approvals"] = "required_approvals"
    count: Annotated[int, Field(ge=1)]
    reset_on_push: bool = False
    reset_rejections_on_push: bool = False
    author_vote_counts: bool = False
    allow_rejections: bool = False
    exclude_last_pusher_vote: bool = False
    require_vote_on_latest_push: bool = False
    require_vote_on_each_push: bool = False


# paths empty: the check applies to every change.
class RequiredCheck(ContractModel):
    kind: Literal["required_check"] = "required_check"
    name: NonEmpty
    producer: NonEmpty
    producer_ref: NonEmpty | None = None
    paths: tuple[NonEmpty, ...] = ()
    run_manually: bool = False
    # 0: a passing result does not expire.
    expires_after_minutes: Annotated[int, Field(ge=0)] = 0


# A status another system posts; which check it becomes on the target is decided later.
class ExternalStatusCheck(ContractModel):
    kind: Literal["external_status"] = "external_status"
    genre: NonEmpty | None = None
    name: NonEmpty
    paths: tuple[NonEmpty, ...] = ()


class WorkItemLinkRequired(ContractModel):
    kind: Literal["work_item_link"] = "work_item_link"


class MergeMethod(StrEnum):
    MERGE = "merge"
    SQUASH = "squash"
    REBASE = "rebase"
    SEMI_LINEAR = "semi_linear"


class AllowedMergeMethods(ContractModel):
    kind: Literal["allowed_merge_methods"] = "allowed_merge_methods"
    methods: Annotated[tuple[MergeMethod, ...], Field(min_length=1), AfterValidator(sorted_unique)]


class AutomaticAIReview(ContractModel):
    kind: Literal["automatic_ai_review"] = "automatic_ai_review"


class ProofOfPresence(ContractModel):
    kind: Literal["proof_of_presence"] = "proof_of_presence"


class ResolveThreadsBeforeMerge(ContractModel):
    kind: Literal["resolve_threads_before_merge"] = "resolve_threads_before_merge"


class PathOwners(ContractModel):
    kind: Literal["path_owners"] = "path_owners"
    owners: Annotated[tuple[Principal, ...], Field(min_length=1)]
    paths: Annotated[tuple[NonEmpty, ...], Field(min_length=1)] = ("*",)
    min_approvals: Annotated[int, Field(ge=1)] = 1


# Branch rules the access compiler derives from Git ACL entries (doc 10, 8.4; ADR-054). GitHub
# has no deny: a ref rule applies to everyone, and the principals still allowed bypass it.
def _principal_order(principals: tuple[Principal, ...]) -> tuple[Principal, ...]:
    unique = {(p.kind, p.id): p for p in principals}
    return tuple(unique[key] for key in sorted(unique))


Bypass = Annotated[tuple[Principal, ...], AfterValidator(_principal_order)]


class RestrictUpdates(ContractModel):
    kind: Literal["restrict_updates"] = "restrict_updates"
    bypass: Bypass = ()


class RestrictCreation(ContractModel):
    kind: Literal["restrict_creation"] = "restrict_creation"
    bypass: Bypass = ()


class BlockForcePush(ContractModel):
    kind: Literal["block_force_push"] = "block_force_push"
    bypass: Bypass = ()


class UnmappedRule(ContractModel):
    kind: Literal["unmapped"] = "unmapped"
    source_signature: NonEmpty


PolicyRule = Annotated[
    RequiredApprovals
    | RequiredCheck
    | ExternalStatusCheck
    | WorkItemLinkRequired
    | AllowedMergeMethods
    | AutomaticAIReview
    | ProofOfPresence
    | ResolveThreadsBeforeMerge
    | PathOwners
    | RestrictUpdates
    | RestrictCreation
    | BlockForcePush
    | UnmappedRule,
    Field(discriminator="kind"),
]


class Enforcement(StrEnum):
    BLOCKING = "blocking"
    ADVISORY = "advisory"
    DISABLED = "disabled"


def _check_policy_scope(scope: ResourceRef) -> None:
    if scope.kind not in POLICY_SCOPES:
        raise ValueError("policies are scoped to a project or a repository")


class PolicyIR(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.CODE
    schema_version: ClassVar[str] = "3.0.0"
    entity: Literal["policy"] = "policy"
    scope: ResourceRef
    ref_pattern: PolicyRefPattern
    enforcement: Enforcement
    rule: PolicyRule
    lowering: Lowering | None = None

    @model_validator(mode="after")
    def _lowering_matches_rule(self) -> Self:
        _check_policy_scope(self.scope)
        unmapped = isinstance(self.rule, UnmappedRule)
        if unmapped and self.lowering is not None:
            raise ValueError("unmapped rules have no lowering until a mapping is approved")
        if not unmapped and self.lowering is None:
            raise ValueError("mapped rules need a lowering")
        return self


class PushPolicyIR(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.CODE
    schema_version: ClassVar[str] = "1.1.0"
    entity: Literal["push_policy"] = "push_policy"
    scope: ResourceRef
    enforcement: Enforcement
    lowering: Lowering
    max_file_size_bytes: Annotated[int, Field(gt=0)] | None = None
    max_path_length: Annotated[int, Field(gt=0)] | None = None
    block_reserved_names: bool = False
    enforce_case: bool = False
    author_email_patterns: tuple[NonEmpty, ...] = ()
    blocked_paths: tuple[NonEmpty, ...] = ()
    block_secrets: bool = False
    # ADO can measure a blob before or after compression.
    max_file_size_uncompressed: bool = False

    @model_validator(mode="after")
    def _restricts_something(self) -> Self:
        _check_policy_scope(self.scope)
        restrictions = (
            self.max_file_size_bytes,
            self.max_path_length,
            self.block_reserved_names,
            self.enforce_case,
            self.author_email_patterns,
            self.blocked_paths,
            self.block_secrets,
        )
        if not any(restrictions):
            raise ValueError("a push policy needs at least one restriction")
        return self


class RepoSettings(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.CODE
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["repo_settings"] = "repo_settings"
    repository: EntityId
    forks_allowed: bool
