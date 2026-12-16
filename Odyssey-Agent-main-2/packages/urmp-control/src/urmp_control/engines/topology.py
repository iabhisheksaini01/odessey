from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from itertools import combinations

from pydantic import BaseModel, JsonValue, ValidationError
from urmp_contracts.tools.ado import (
    PipelinesResources,
    ProjectMemberships,
    Repositories,
    Submodules,
    WorkItemCount,
)
from urmp_contracts.topology import (
    MAX_EXAMPLES,
    MAX_REASON,
    CrossProjectLink,
    LinkKind,
    ProjectException,
    ProjectFacts,
    ProjectRef,
    TopologyEvidence,
    TopologyProposal,
    Unread,
    ledger_ref,
    name_key,
)

# The topology evidence summary and the Topology Agent's fallback (doc 10, 6.2; doc 7, 0.1 and
# 0.2; ADR-041). Pure: the reads come in, already made through the gateway; every fact and link
# keeps the ledger rows of the reads behind it, so the agent and the human can check them.

EMPTY_REASON = "no repository with commits, no pipelines and no work items"
UNREADABLE_REASON = "no read of it succeeded"


# One gateway read: its result, or the error code it ended with.
@dataclass(frozen=True, slots=True)
class Read[T: BaseModel]:
    tool: str
    ledger_id: str
    value: T | None = None
    code: str | None = None

    def __post_init__(self) -> None:
        if (self.value is None) == (self.code is None):
            raise ValueError(f"{self.tool}: a read has a value or an error code, not both")

    @property
    def ref(self) -> str:
        return ledger_ref(self.ledger_id)


@dataclass(frozen=True, slots=True)
class ProjectReads:
    project: ProjectRef
    memberships: Read[ProjectMemberships]
    pipelines: Read[PipelinesResources]
    repositories: Read[Repositories]
    submodules: tuple[tuple[str, Read[Submodules]], ...]
    work_items: Read[WorkItemCount]

    def reads(self) -> tuple[Read[BaseModel], ...]:
        submodules = tuple(read for _, read in self.submodules)
        return (self.memberships, self.pipelines, self.repositories, *submodules, self.work_items)


Record = dict[str, JsonValue]


def _read_record(read: Read[BaseModel]) -> Record:
    value = None if read.value is None else read.value.model_dump(mode="json")
    return {"tool": read.tool, "ledger_id": read.ledger_id, "value": value, "code": read.code}


def _read_from[M: BaseModel](raw: JsonValue, model: type[M], what: str) -> Read[M]:
    if not isinstance(raw, dict):
        raise ValueError(f"saved {what} read is malformed")
    tool, ledger_id, value, code = (raw.get(k) for k in ("tool", "ledger_id", "value", "code"))
    if not isinstance(tool, str) or not isinstance(ledger_id, str):
        raise ValueError(f"saved {what} read is malformed")
    if code is not None and not isinstance(code, str):
        raise ValueError(f"saved {what} read is malformed")
    try:
        parsed = None if value is None else model.model_validate(value)
    except ValidationError:
        raise ValueError(f"saved {what} read breaks its contract") from None
    return Read(tool=tool, ledger_id=ledger_id, value=parsed, code=code)


# A project's reads as they are saved once they are all made (ADR-041), and back.
def reads_record(reads: ProjectReads) -> Record:
    return {
        "project": reads.project.model_dump(mode="json"),
        "memberships": _read_record(reads.memberships),
        "pipelines": _read_record(reads.pipelines),
        "repositories": _read_record(reads.repositories),
        "submodules": [
            {"repository": repo, "read": _read_record(read)} for repo, read in reads.submodules
        ],
        "work_items": _read_record(reads.work_items),
    }


def reads_from_record(raw: Record) -> ProjectReads:
    try:
        project = ProjectRef.model_validate(raw.get("project"))
    except ValidationError:
        raise ValueError("saved project is malformed") from None
    submodules = raw.get("submodules")
    if not isinstance(submodules, list):
        raise ValueError("saved submodules are malformed")
    pairs = []
    for entry in submodules:
        if not isinstance(entry, dict) or not isinstance(entry.get("repository"), str):
            raise ValueError("saved submodules are malformed")
        read = _read_from(entry.get("read"), Submodules, "submodules")
        pairs.append((str(entry["repository"]), read))
    return ProjectReads(
        project=project,
        memberships=_read_from(raw.get("memberships"), ProjectMemberships, "memberships"),
        pipelines=_read_from(raw.get("pipelines"), PipelinesResources, "pipelines"),
        repositories=_read_from(raw.get("repositories"), Repositories, "repositories"),
        submodules=tuple(pairs),
        work_items=_read_from(raw.get("work_items"), WorkItemCount, "work items"),
    )


def _refs(reads: Iterable[Read[BaseModel]]) -> tuple[str, ...]:
    return _sorted({read.ref for read in reads})


def _sorted(refs: Iterable[str]) -> tuple[str, ...]:
    return tuple(sorted(set(refs), key=_ledger_order))


# Ledger ids grow with each call; numbers sort as numbers so the summary reads in call order.
def _ledger_order(ref: str) -> tuple[int, str]:
    tail = ref.rpartition("_")[2].rpartition(":")[2]
    return (int(tail), ref) if tail.isdigit() else (0, ref)


def _people(memberships: ProjectMemberships) -> set[str]:
    return {m.descriptor for g in memberships.items for m in g.members if m.kind == "user"}


def _outside_groups(memberships: ProjectMemberships) -> int:
    own = {g.descriptor for g in memberships.items}
    return len({m.descriptor for g in memberships.items for m in g.members
                if m.kind == "group" and m.descriptor not in own})  # fmt: skip


def _facts(reads: ProjectReads) -> ProjectFacts:
    repos, pipelines = reads.repositories.value, reads.pipelines.value
    memberships, work_items = reads.memberships.value, reads.work_items.value
    unread = tuple(
        Unread(tool=read.tool, code=read.code) for read in reads.reads() if read.code is not None
    )
    return ProjectFacts(
        project=reads.project,
        repositories=len(repos.items) if repos else None,
        repositories_with_commits=(
            sum(1 for r in repos.items if r.default_branch is not None and r.size > 0)
            if repos else None
        ),
        pipelines=len(pipelines.items) if pipelines else None,
        work_items=work_items.count if work_items else None,
        people=len(_people(memberships)) if memberships else None,
        outside_groups=_outside_groups(memberships) if memberships else None,
        unread=unread,
        evidence=_refs(reads.reads()),
    )  # fmt: skip


@dataclass
class _Link:
    count: int = 0
    examples: list[str] = field(default_factory=list)
    refs: set[str] = field(default_factory=set)

    def add(self, example: str | None, reads: Iterable[Read[BaseModel]]) -> None:
        self.count += 1
        if example is not None and example not in self.examples:
            self.examples.append(example)
        self.refs |= {read.ref for read in reads}


class _Links:
    def __init__(self, projects: Sequence[ProjectRef]) -> None:
        self._names = {name_key(p.name): p.name for p in projects}
        self.found: dict[tuple[LinkKind, str, str], _Link] = defaultdict(_Link)

    # A project another names but the org does not list is kept as written.
    def name(self, project: str) -> str:
        return self._names.get(name_key(project), project)

    def add(
        self, kind: LinkKind, source: str, target: str, example: str | None,
        *reads: Read[BaseModel],
    ) -> None:  # fmt: skip
        if name_key(source) != name_key(target):
            self.found[(kind, self.name(source), self.name(target))].add(example, reads)

    def links(self) -> tuple[CrossProjectLink, ...]:
        return tuple(
            CrossProjectLink(
                kind=kind, from_project=source, to_project=target, count=link.count,
                examples=tuple(link.examples[:MAX_EXAMPLES]),
                evidence=_sorted(link.refs),
            )
            for (kind, source, target), link in sorted(self.found.items())
        )  # fmt: skip


def _pipeline_links(links: _Links, reads: ProjectReads) -> None:
    pipelines = reads.pipelines.value
    for pipeline in pipelines.items if pipelines else ():
        for resource in pipeline.repositories:
            if resource.project is None:
                continue
            example = f"{reads.project.name}/{pipeline.name} uses {resource.name}"
            links.add("pipeline_template", reads.project.name, resource.project, example,
                      reads.pipelines)  # fmt: skip


def _submodule_links(links: _Links, reads: ProjectReads, source_org: str) -> None:
    for repo, read in reads.submodules:
        for submodule in read.value.items if read.value else ():
            if submodule.project is None or submodule.organization is None:
                continue
            if name_key(submodule.organization) != name_key(source_org):
                continue
            example = f"{reads.project.name}/{repo} has {submodule.project}/{submodule.repository}"
            links.add("submodule", reads.project.name, submodule.project, example, read)


def _group_links(links: _Links, all_reads: Sequence[ProjectReads]) -> None:
    owner = {
        g.descriptor: (reads, g.principal_name)
        for reads in all_reads
        if reads.memberships.value
        for g in reads.memberships.value.items
    }
    for reads in all_reads:
        for group in reads.memberships.value.items if reads.memberships.value else ():
            for member in group.members:
                found = owner.get(member.descriptor)
                if found is None:
                    continue
                other, member_name = found
                example = f"{group.principal_name} contains {member_name}"
                links.add("nested_group", reads.project.name, other.project.name, example,
                          reads.memberships, other.memberships)  # fmt: skip


# People are counted, never named: the summary goes to a model (coding standards: prompts get the
# minimum fields).
def _people_links(links: _Links, all_reads: Sequence[ProjectReads]) -> None:
    known = [r for r in all_reads if r.memberships.value]
    for a, b in combinations(sorted(known, key=lambda r: name_key(r.project.name)), 2):
        if a.memberships.value is None or b.memberships.value is None:
            continue
        for _ in _people(a.memberships.value) & _people(b.memberships.value):
            links.add("shared_people", a.project.name, b.project.name, None,
                      a.memberships, b.memberships)  # fmt: skip


def summarize(
    tenant: str,
    run_id: str,
    listed_ledger_id: str,
    reads: Sequence[ProjectReads],
    *,
    source_org: str,
) -> TopologyEvidence:
    links = _Links([r.project for r in reads])
    for project in reads:
        _pipeline_links(links, project)
        _submodule_links(links, project, source_org)
    _group_links(links, reads)
    _people_links(links, reads)
    return TopologyEvidence(
        tenant=tenant,
        run_id=run_id,
        projects=tuple(_facts(r) for r in reads),
        links=links.links(),
        evidence=(ledger_ref(listed_ledger_id),),
    )


def _link_counts(evidence: TopologyEvidence) -> str:
    kinds: dict[str, int] = defaultdict(int)
    for link in evidence.links:
        kinds[link.kind] += 1
    words = {
        "pipeline_template": "project pairs share pipeline templates",
        "submodule": "project pairs share code through submodules",
        "shared_people": "project pairs share people",
        "nested_group": "project pairs nest each other's groups",
    }
    return "; ".join(f"{kinds[kind]} {text}" for kind, text in words.items())


def _exception(facts: ProjectFacts) -> ProjectException:
    if facts.unreadable:
        codes = ", ".join(sorted({u.code for u in facts.unread}))
        text = f"{UNREADABLE_REASON}: {codes}"
    else:
        text = EMPTY_REASON
    return ProjectException(project=facts.project.name, suggest="exclude", reason=text)


# The catalog fallback (doc 10, 4.3): option A, for a human to decide. Rules decide what they
# can: a project that is empty, or that no read could see, is suggested for exclusion.
def fallback_proposal(evidence: TopologyEvidence, reason: str) -> TopologyProposal:
    empty = [facts for facts in evidence.projects if facts.empty]
    unreadable = [facts for facts in evidence.projects if facts.unreadable]
    flagged = [facts for facts in evidence.projects if facts.empty or facts.unreadable]
    cited = [ref for link in evidence.links for ref in link.evidence]
    cited += [ref for facts in flagged for ref in facts.evidence]
    text = (
        f"The Topology Agent gave no proposal ({reason}). Option A, one org, is the default. "
        f"The evidence shows {_link_counts(evidence)}; {len(empty)} empty projects; "
        f"{len(unreadable)} unreadable projects."
    )
    return TopologyProposal(
        recommended="A",
        reason=text[:MAX_REASON],
        evidence=_sorted(cited) or evidence.evidence,
        exceptions=tuple(_exception(facts) for facts in flagged),
        status="needs_human_decision",
    )
