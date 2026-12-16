from collections import defaultdict, deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from urmp_contracts.canonical.access import (
    AccessControlEntry,
    AccessFlag,
    AccessGrant,
    BypassGrant,
    EffectiveAccess,
    Permission,
    RepoRole,
)
from urmp_contracts.canonical.code import (
    BlockForcePush,
    PolicyIR,
    Repository,
    RestrictCreation,
    RestrictUpdates,
)
from urmp_contracts.canonical.entity import Principal, ResourceKind, ResourceRef, SourceRef
from urmp_contracts.canonical.identity import Identity, IdentityKind, Membership
from urmp_contracts.digest import sha256_hex
from urmp_contracts.ids import make_entity_id

# Effective access and its compilation to GitHub (doc 10, 8.4; ADR-054). Pure: the same records
# give the same result.
#
# Compute: a principal's groups are expanded transitively. Entries apply level by level, the
# organization's first, then the project's, the repository's and a branch's: a level's allows add
# to what is inherited and its denies remove from it, so a more specific level overrides an
# inherited one, and within a level a deny wins.
#
# Compile (additive only, GitHub has no deny): each ADO principal's effective permissions on a
# repository become a role; bypass permissions become bypass grants; what ADO denies on a ref
# becomes a rule on that ref that the principals still allowed bypass.
COMPILER = "azure-devops/access.compiler@1.0.0"
PROVIDER = "azure-devops"
ALL_BRANCHES = "refs/heads/*"
P = Permission
# GitHub write is pushing refs. Commenting on pull requests needs only read, and a tag alone has
# no role of its own on GitHub, so it is flagged as lost rather than raised to write.
REF_WRITE = frozenset({P.CONTRIBUTE, P.CREATE_BRANCH})
# What GitHub's admin role adds over maintain. ADO no longer grants Administer; its admin groups
# hold these rights instead, so holding them all is admin and GitHub admin widens nothing.
ADMIN_RIGHTS = frozenset(
    {P.MANAGE_PERMISSIONS, P.MANAGE_POLICIES, P.DELETE_REPOSITORY, P.RENAME_REPOSITORY}
)


@dataclass(frozen=True, slots=True)
class RepoKey:
    project: str
    repository: str

    @property
    def resource(self) -> ResourceRef:
        return ResourceRef(
            kind=ResourceKind.REPOSITORY, project=self.project, repository=self.repository
        )

    @property
    def scope(self) -> str:
        return f"{self.project}/{self.repository}"


@dataclass(frozen=True, slots=True)
class State:
    granted: frozenset[Permission]
    sources: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Entries:
    org: tuple[AccessControlEntry, ...]
    project: Mapping[str, tuple[AccessControlEntry, ...]]
    repository: Mapping[RepoKey, tuple[AccessControlEntry, ...]]
    branch: Mapping[RepoKey, Mapping[str, tuple[AccessControlEntry, ...]]]

    @classmethod
    def of(cls, entries: Iterable[AccessControlEntry]) -> "Entries":
        org: list[AccessControlEntry] = []
        project: dict[str, list[AccessControlEntry]] = defaultdict(list)
        repository: dict[RepoKey, list[AccessControlEntry]] = defaultdict(list)
        branch: dict[RepoKey, dict[str, list[AccessControlEntry]]] = defaultdict(
            lambda: defaultdict(list)
        )
        for entry in sorted(entries, key=lambda e: e.id):
            r = entry.resource
            if r.kind is ResourceKind.ORG:
                org.append(entry)
            elif r.kind is ResourceKind.PROJECT and r.project:
                project[r.project].append(entry)
            elif r.project and r.repository:
                key = RepoKey(r.project, r.repository)
                if r.kind is ResourceKind.REPOSITORY:
                    repository[key].append(entry)
                elif r.ref:
                    branch[key][r.ref].append(entry)
        return cls(
            tuple(org),
            {k: tuple(v) for k, v in project.items()},
            {k: tuple(v) for k, v in repository.items()},
            {k: {ref: tuple(v) for ref, v in refs.items()} for k, refs in branch.items()},
        )

    def levels(self, key: RepoKey) -> tuple[tuple[AccessControlEntry, ...], ...]:
        return (
            self.org,
            self.project.get(key.project, ()),
            self.repository.get(key, ()),
        )

    def refs(self, key: RepoKey) -> list[str]:
        return sorted(self.branch.get(key, {}))


# Direct parents of each principal, from membership records.
def parents_of(memberships: Iterable[Membership]) -> dict[str, frozenset[str]]:
    found: dict[str, set[str]] = defaultdict(set)
    for membership in memberships:
        found[membership.member].add(membership.group)
    return {member: frozenset(groups) for member, groups in found.items()}


def subjects_of(principal: str, parents: Mapping[str, frozenset[str]]) -> frozenset[str]:
    seen = {principal}
    queue = deque([principal])
    while queue:
        for group in parents.get(queue.popleft(), frozenset()):
            if group not in seen:
                seen.add(group)
                queue.append(group)
    return frozenset(seen)


def _apply(
    state: dict[Permission, set[str]],
    entries: Sequence[AccessControlEntry],
    subjects: frozenset[str],
) -> None:
    mine = [e for e in entries if e.subject.id in subjects]
    denied = {p for e in mine for p in e.deny}
    for permission in denied:
        state.pop(permission, None)
    for entry in mine:
        for permission in entry.allow:
            if permission not in denied:
                state.setdefault(permission, set()).add(entry.id)


def _state(state: Mapping[Permission, set[str]]) -> State:
    sources = sorted({source for ids in state.values() for source in ids})
    return State(frozenset(state), tuple(sources))


def effective(subjects: frozenset[str], key: RepoKey, entries: Entries) -> State:
    state: dict[Permission, set[str]] = {}
    for level in entries.levels(key):
        _apply(state, level, subjects)
    return _state(state)


def on_branch(subjects: frozenset[str], key: RepoKey, ref: str, entries: Entries) -> State:
    state: dict[Permission, set[str]] = {}
    for level in (*entries.levels(key), entries.branch.get(key, {}).get(ref, ())):
        _apply(state, level, subjects)
    return _state(state)


def role_of(granted: frozenset[Permission]) -> tuple[RepoRole | None, tuple[AccessFlag, ...]]:
    if P.ADMINISTER in granted or granted >= ADMIN_RIGHTS:
        return RepoRole.ADMIN, ()
    # Managing access on GitHub needs admin, which also grants settings and deletion.
    if P.MANAGE_PERMISSIONS in granted:
        return RepoRole.ADMIN, ("widens_to_admin",)
    if granted & REF_WRITE:
        return RepoRole.WRITE, ()
    if P.READ in granted:
        return RepoRole.READ, ("loses_tag_creation",) if P.CREATE_TAG in granted else ()
    return None, ()


@dataclass(frozen=True, slots=True)
class Access:
    effective: tuple[EffectiveAccess, ...]
    grants: tuple[AccessGrant, ...]
    bypasses: tuple[BypassGrant, ...]
    rules: tuple[PolicyIR, ...]
    matrix: tuple[dict[str, Any], ...]
    principals: tuple[Principal, ...] = field(default=())


def _id(tenant: str, scope: str, entity: str, *parts: str) -> str:
    key = sha256_hex("\n".join(parts).encode())[:24]
    return make_entity_id(
        tenant=tenant, provider=PROVIDER, scope=scope, entity=entity, source_id=key
    )


def _source(ref: str) -> dict[str, str]:
    return SourceRef(provider=PROVIDER, ref=ref, skill=COMPILER).model_dump()


# Every principal an entry allows something to: each group is one planned team, each person a
# direct collaborator.
def _principals(entries: Iterable[AccessControlEntry]) -> list[Principal]:
    found = {(e.subject.kind, e.subject.id): e.subject for e in entries if e.allow}
    return [found[key] for key in sorted(found)]


# Subjects whose entries only deny: they grant nothing, but a deny still narrows their members,
# so the rules check them. They never bypass a rule.
def _denying(entries: Sequence[AccessControlEntry]) -> list[Principal]:
    allowing = {(e.subject.kind, e.subject.id) for e in entries if e.allow}
    found = {(e.subject.kind, e.subject.id): e.subject for e in entries
             if e.deny and (e.subject.kind, e.subject.id) not in allowing}  # fmt: skip
    return [found[key] for key in sorted(found)]


def _grant(
    tenant: str, key: RepoKey, principal: Principal, state: State, kinds: Mapping[str, str]
) -> AccessGrant | None:
    role, flags = role_of(state.granted)
    if role is None or not state.sources:
        return None
    marks: list[AccessFlag] = list(flags)
    if principal.kind == "identity":
        marks.append("direct_grant")
        if kinds.get(principal.id) == IdentityKind.GUEST:
            marks.append("guest")
    return AccessGrant.model_validate(
        {
            "id": _id(tenant, key.scope, "access_grant", principal.id),
            "source": _source(f"grant/{key.scope}"),
            "principal": principal.model_dump(),
            "resource": key.resource.model_dump(),
            "role": role,
            "derived_from": list(state.sources),
            "flags": marks,
        }
    )


def _bypasses(tenant: str, key: RepoKey, principal: Principal, state: State) -> list[BypassGrant]:
    found = []
    for permission, mode in ((P.BYPASS_PULL_REQUEST_POLICIES, "pull_request"),
                             (P.BYPASS_POLICIES, "always")):  # fmt: skip
        if permission in state.granted:
            found.append(
                BypassGrant.model_validate(
                    {
                        "id": _id(tenant, key.scope, "bypass_grant", principal.id, mode),
                        "source": _source(f"bypass/{key.scope}"),
                        "principal": principal.model_dump(),
                        "resource": key.resource.model_dump(),
                        "mode": mode,
                        "derived_from": list(state.sources),
                    }
                )
            )
    return found


def _rule(tenant: str, key: RepoKey, ref: str, rule: Any, lowering: str) -> PolicyIR:
    return PolicyIR.model_validate(
        {
            "id": _id(tenant, key.scope, "policy", rule.kind, ref),
            "source": _source(f"rule/{key.scope}/{rule.kind}"),
            "scope": key.resource.model_dump(),
            "ref_pattern": ref,
            "enforcement": "blocking",
            "rule": rule.model_dump(),
            "lowering": lowering,
        }
    )


def _rules(
    tenant: str,
    key: RepoKey,
    principals: Sequence[Principal],
    states: Mapping[tuple[Any, str], State],
    entries: Entries,
    parents: Mapping[str, frozenset[str]],
    denying: Sequence[Principal] = (),
) -> list[PolicyIR]:
    def holding(permission: Permission) -> tuple[Principal, ...]:
        return tuple(p for p in principals if permission in states[(p.kind, p.id)].granted)

    # ADO blocks force pushes unless allowed; GitHub allows them unless a rule blocks them.
    rules = [_rule(tenant, key, ALL_BRANCHES, BlockForcePush(bypass=holding(P.FORCE_PUSH)),
                   "native")]  # fmt: skip
    checked = [*principals, *denying]
    writers = [p for p in checked if states[(p.kind, p.id)].granted & REF_WRITE]
    if any(P.CREATE_BRANCH not in states[(p.kind, p.id)].granted for p in writers):
        creation = RestrictCreation(bypass=holding(P.CREATE_BRANCH))
        rules.append(_rule(tenant, key, ALL_BRANCHES, creation, "emulated"))
    for ref in entries.refs(key):
        on_ref = {
            (p.kind, p.id): on_branch(subjects_of(p.id, parents), key, ref, entries)
            for p in checked
        }
        lost = [p for p in checked if P.CONTRIBUTE in states[(p.kind, p.id)].granted
                and P.CONTRIBUTE not in on_ref[(p.kind, p.id)].granted]  # fmt: skip
        if lost:
            allowed = tuple(p for p in principals if P.CONTRIBUTE in on_ref[(p.kind, p.id)].granted)
            rules.append(_rule(tenant, key, ref, RestrictUpdates(bypass=allowed), "native"))
    return rules


def _matrix_row(
    identity: Identity,
    key: RepoKey,
    state: State,
    entries: Entries,
    subjects: frozenset[str],
    via: Sequence[str],
) -> dict[str, Any]:
    overrides: dict[str, dict[str, bool]] = {}
    for ref in entries.refs(key):
        branch = on_branch(subjects, key, ref, entries)
        changed = sorted(branch.granted ^ state.granted)
        if changed:
            overrides[ref] = {str(p): p in branch.granted for p in changed}
    role, flags = role_of(state.granted)
    return {
        "identity": identity.id,
        "name": identity.display_name,
        "resource": f"repo:{key.scope}",
        "effective": sorted(str(p) for p in state.granted),
        "branch_overrides": overrides,
        "sources": list(state.sources),
        "role": role,
        "flags": list(flags),
        "via": list(via),
    }


def compute_access(
    tenant: str,
    identities: Sequence[Identity],
    memberships: Sequence[Membership],
    entries: Sequence[AccessControlEntry],
    repositories: Sequence[Repository],
) -> Access:
    index = Entries.of(entries)
    parents = parents_of(memberships)
    keys = sorted({RepoKey(r.project, r.name) for r in repositories},
                  key=lambda k: (k.project, k.repository))  # fmt: skip
    principals = _principals(entries)
    denying = _denying(entries)
    kinds = {i.id: i.kind for i in identities}
    people = [i for i in sorted(identities, key=lambda i: i.id)
              if i.kind is not IdentityKind.NO_ACCOUNT_AUTHOR]  # fmt: skip
    effective_records: list[EffectiveAccess] = []
    grants: list[AccessGrant] = []
    bypasses: list[BypassGrant] = []
    rules: list[PolicyIR] = []
    matrix: list[dict[str, Any]] = []
    for key in keys:
        states = {(p.kind, p.id): effective(subjects_of(p.id, parents), key, index)
                  for p in (*principals, *denying)}  # fmt: skip
        for principal in principals:
            state = states[(principal.kind, principal.id)]
            grant = _grant(tenant, key, principal, state, kinds)
            if grant is not None:
                grants.append(grant)
            bypasses += _bypasses(tenant, key, principal, state)
        rules += _rules(tenant, key, principals, states, index, parents, denying)
        granting = {g.principal.id for g in grants if g.resource == key.resource}
        for identity in people:
            subjects = subjects_of(identity.id, parents)
            state = effective(subjects, key, index)
            if not state.granted:
                continue
            effective_records.append(
                EffectiveAccess.model_validate(
                    {
                        "id": _id(tenant, key.scope, "effective_access", identity.id),
                        "source": _source(f"effective/{key.scope}"),
                        "subject": {"kind": "identity", "id": identity.id},
                        "resource": key.resource.model_dump(),
                        "granted": sorted(state.granted),
                        "sources": list(state.sources),
                    }
                )
            )
            via = sorted(subjects & granting)
            matrix.append(_matrix_row(identity, key, state, index, subjects, via))
    return Access(
        tuple(effective_records), tuple(grants), tuple(bypasses), tuple(rules), tuple(matrix),
        tuple(principals),
    )  # fmt: skip


# A human narrowed these principals: admin they got only for managing permissions becomes
# maintain, which keeps settings and deletion off and loses permission management.
def downgrade(access: Access, principals: Iterable[str]) -> Access:
    narrowed = frozenset(principals)
    grants = []
    for grant in access.grants:
        if grant.principal.id in narrowed and "widens_to_admin" in grant.flags:
            flags = (*grant.flags, "downgraded")
            grant = grant.model_copy(update={"role": RepoRole.MAINTAIN, "flags": flags})
            grant = AccessGrant.model_validate(grant.model_dump())
        grants.append(grant)
    return replace(access, grants=tuple(grants))


# Each principal whose grants widen to admin, with the repositories, in principal order.
def widening(access: Access) -> dict[tuple[str, str], list[str]]:
    found: dict[tuple[str, str], list[str]] = defaultdict(list)
    for grant in access.grants:
        if "widens_to_admin" in grant.flags and grant.resource.repository is not None:
            key = (grant.principal.kind, grant.principal.id)
            found[key].append(f"{grant.resource.project}/{grant.resource.repository}")
    return {key: sorted(found[key]) for key in sorted(found)}
