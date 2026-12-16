from collections import Counter
from collections.abc import Iterable
from typing import Annotated, ClassVar, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.ids import NonEmpty, RunId, Slug, ToolName
from urmp_contracts.runs import Topology

# What the topology decision reads and decides (doc 10, 6.2; doc 7, Phase 0; ADR-041): facts
# per project and links between projects, each traced to the ledger rows of the reads behind
# it; the Topology Agent's proposal; and the human decision that fixes the target shape.

LedgerRef = Annotated[str, Field(pattern=r"^ledger:[A-Za-z0-9._:-]+$", max_length=200)]
Suggestion = Literal["exclude", "own_org"]
LinkKind = Literal["pipeline_template", "submodule", "shared_people", "nested_group"]
ProposalSource = Literal["agent", "fallback"]
MAX_REASON = 2000
MAX_EXAMPLES = 5


def ledger_ref(ledger_id: str) -> str:
    return f"ledger:{ledger_id}"


# ADO project names are unique in an org without regard to case.
def name_key(name: str) -> str:
    return name.casefold()


def _repeated(values: Iterable[str]) -> list[str]:
    return sorted(value for value, n in Counter(values).items() if n > 1)


class ProjectRef(ContractModel):
    id: UUID
    name: NonEmpty


# A read that failed: the facts it would have given are unknown, never zero.
class Unread(ContractModel):
    tool: ToolName
    code: NonEmpty


# One project's facts. A count is None when the read behind it failed. people counts distinct
# users who are direct members of the project's groups; members of groups from outside the
# project (org groups, Entra groups) are not expanded and are counted in outside_groups.
class ProjectFacts(ContractModel):
    project: ProjectRef
    repositories: Annotated[int, Field(ge=0)] | None
    repositories_with_commits: Annotated[int, Field(ge=0)] | None
    pipelines: Annotated[int, Field(ge=0)] | None
    work_items: Annotated[int, Field(ge=0)] | None
    people: Annotated[int, Field(ge=0)] | None
    outside_groups: Annotated[int, Field(ge=0)] | None
    unread: tuple[Unread, ...] = ()
    evidence: tuple[LedgerRef, ...]

    # Empty only when every fact is known: an unread fact may hide content.
    @property
    def empty(self) -> bool:
        counts = (self.repositories_with_commits, self.pipelines, self.work_items)
        return all(count == 0 for count in counts)

    # No read of the project succeeded, such as one the gateway's deny rules cover: discovery
    # cannot read it either.
    @property
    def unreadable(self) -> bool:
        counts = (
            self.repositories,
            self.repositories_with_commits,
            self.pipelines,
            self.work_items,
            self.people,
            self.outside_groups,
        )
        return all(count is None for count in counts)


# from_project depends on to_project (its pipelines use a template repo there, its repos have
# a submodule there, its group contains a group there); shared_people pairs are sorted by name.
class CrossProjectLink(ContractModel):
    kind: LinkKind
    from_project: NonEmpty
    to_project: NonEmpty
    count: Annotated[int, Field(gt=0)]
    examples: Annotated[tuple[NonEmpty, ...], Field(max_length=MAX_EXAMPLES)] = ()
    evidence: Annotated[tuple[LedgerRef, ...], Field(min_length=1)]


class TopologyEvidence(ContractModel):
    tenant: Slug
    run_id: RunId
    projects: tuple[ProjectFacts, ...]
    links: tuple[CrossProjectLink, ...]
    evidence: Annotated[tuple[LedgerRef, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _projects_once(self) -> Self:
        repeated = _repeated(name_key(p.project.name) for p in self.projects)
        if repeated:
            raise ValueError(f"projects listed more than once: {', '.join(repeated)}")
        return self

    def refs(self) -> frozenset[str]:
        found = {*self.evidence}
        found |= {ref for facts in self.projects for ref in facts.evidence}
        found |= {ref for link in self.links for ref in link.evidence}
        return frozenset(found)

    def find(self, name: str) -> ProjectFacts | None:
        return next((p for p in self.projects if name_key(p.project.name) == name_key(name)), None)


class ProjectException(ContractModel):
    project: NonEmpty
    suggest: Suggestion
    reason: Annotated[str, Field(min_length=1, max_length=1000)]


# The Topology Agent's output (doc 10, 6.2). The topology is always a human's decision, so the
# only status is needs_human_decision.
class TopologyProposal(ContractModel):
    schema_version: ClassVar[str] = "1.0.0"

    recommended: Topology
    reason: Annotated[str, Field(min_length=1, max_length=MAX_REASON)]
    evidence: tuple[LedgerRef, ...]
    exceptions: tuple[ProjectException, ...] = ()
    status: Literal["needs_human_decision"]

    @model_validator(mode="after")
    def _one_exception_per_project(self) -> Self:
        repeated = _repeated(name_key(e.project) for e in self.exceptions)
        if repeated:
            raise ValueError(f"exceptions name a project more than once: {', '.join(repeated)}")
        return self


# What WF1 asks a human about (doc 10, 6.2): the proposal, who made it, and every project of the
# org, from which the run's scopes come once the decision excludes some.
class TopologyQuestion(ContractModel):
    tenant: Slug
    run_id: RunId
    proposal: TopologyProposal
    source: ProposalSource
    reason: NonEmpty | None = None
    projects: tuple[ProjectRef, ...]

    @model_validator(mode="after")
    def _fits(self) -> Self:
        if (self.source == "fallback") != (self.reason is not None):
            raise ValueError("a reason is given exactly when the proposal is a fallback")
        known = {name_key(p.name) for p in self.projects}
        unknown = sorted(
            e.project for e in self.proposal.exceptions if name_key(e.project) not in known
        )
        if unknown:
            raise ValueError(
                f"exceptions name projects the org does not have: {', '.join(unknown)}"
            )
        return self

    def project(self, name: str) -> ProjectRef:
        return next(p for p in self.projects if name_key(p.name) == name_key(name))


# The decision (doc 10, 6.2): the topology, the projects left out of the run, and under C the
# projects that get an org of their own. Who answered, and when, is in the run's answers.
class TopologyDecision(ContractModel):
    tenant: Slug
    run_id: RunId
    topology: Topology
    excluded: tuple[ProjectRef, ...] = ()
    own_org: tuple[ProjectRef, ...] = ()

    @model_validator(mode="after")
    def _fits(self) -> Self:
        if self.own_org and self.topology != "C":
            raise ValueError("only topology C gives single projects an org of their own")
        both = {p.id for p in self.excluded} & {p.id for p in self.own_org}
        if both:
            raise ValueError("a project is either excluded or given its own org, not both")
        return self

    def included(self, projects: Iterable[ProjectRef]) -> tuple[ProjectRef, ...]:
        left_out = {p.id for p in self.excluded}
        return tuple(p for p in projects if p.id not in left_out)
