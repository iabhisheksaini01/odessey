from typing import Annotated, Literal

from pydantic import Field

from urmp_contracts.base import ContractModel
from urmp_contracts.ids import NonEmpty
from urmp_contracts.settings import GitHubOrg

# The rule sandbox's GitHub tools (doc 10, 11.3; ADR-065): the steps of a behavioural scenario.
# Only a sandbox principal may call them, and only in the sandbox org. Each reports what GitHub
# did, including a refusal, as an observation the scenario's expectation is checked against.
RepoName = Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,100}$")]
BranchName = Annotated[str, Field(pattern=r"^[A-Za-z0-9._/-]{1,200}$")]
# GitHub's Contents API takes a file up to 100 MB; a step never sends more.
MAX_FILE_BYTES = 100 * 1024 * 1024


class SandboxRepo(ContractModel):
    org: GitHubOrg
    repo: RepoName


# A file of size_bytes of fixed filler bytes, committed to branch. Content is never taken from
# anywhere: the step needs a path and a size, nothing else.
class SandboxFile(SandboxRepo):
    branch: BranchName
    path: Annotated[str, Field(min_length=1, max_length=4096, pattern=r"^[^/].*[^/]$|^[^/]$")]
    size_bytes: Annotated[int, Field(ge=1, le=MAX_FILE_BYTES)]


class SandboxBranch(SandboxRepo):
    branch: BranchName
    start: BranchName


# Replaces branch with a commit that does not descend from it.
class SandboxForcePush(SandboxRepo):
    branch: BranchName


class SandboxPull(SandboxRepo):
    head: BranchName
    base: BranchName
    title: Annotated[str, Field(min_length=1, max_length=200)]


# A pull request is named by its branches, so every argument is known before the run.
class SandboxMerge(SandboxRepo):
    head: BranchName
    base: BranchName
    method: Literal["merge", "squash", "rebase"] = "merge"


class SandboxCheck(SandboxRepo):
    ref: BranchName
    name: NonEmpty


Outcome = Literal[
    "created", "deleted", "absent", "accepted", "refused", "opened", "merged", "blocked",
    "success", "failure", "pending", "missing",
]  # fmt: skip


# What a step saw: GitHub's status and, for a refusal, the first part of its message.
class SandboxResult(SandboxRepo):
    outcome: Outcome
    status: int | None = None
    detail: Annotated[str, Field(max_length=500)] | None = None
