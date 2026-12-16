from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import JsonValue
from urmp_contracts.errors import ConfigError
from urmp_contracts.identity_map import IdentityLink
from urmp_contracts.ids import make_operation_id
from urmp_contracts.org_dag import DagEdge, DroppedOp, EdgeType, PlannedOp
from urmp_contracts.reconcile import (
    DECIDED,
    DesiredObject,
    ReconcileItem,
    reconcile_decision_id,
)
from urmp_contracts.skills import Skill, TargetOperations

from urmp_control.engines.references import renamed, values
from urmp_control.engines.snapshot import keyed

# The org DAG (doc 10, 10.1; ADR-057). Pure: each reconcile item and its answer become the
# operations its target skill declares, at their levels. A reference waits for the object it names,
# under the name a human chose for it; whatever needs an object that will not exist is dropped with
# why. The order is level first, then the edges; a cycle or an edge to a later level fails the plan.
INVITATION = "identity.invitation"
RULESET = "code.ruleset"
OBJECT = "object"


@dataclass(slots=True)
class Dag:
    operations: list[PlannedOp] = field(default_factory=list)
    dropped: list[DroppedOp] = field(default_factory=list)


# One operation. Its id comes from the object's reconcile key and the kind, never from a name a
# rename changes, so every edge to it stays valid.
@dataclass(slots=True)
class _Op:
    run_id: str
    entity: str
    key: str
    name: str
    kind: str
    level: int
    item: dict[str, Any]
    applies_to: str
    # The object's name before any rename: what references and the object table use.
    origin: str = ""
    # A follow-up's field that must hold something, or the operation has nothing to do.
    when: str | None = None
    parent: str | None = None
    decision: str | None = None
    sources: tuple[str, ...] = ()
    after: set[tuple[str, EdgeType, str]] = field(default_factory=set)

    @property
    def operation_id(self) -> str:
        basis = f"{self.entity}:{self.key}"
        return make_operation_id(run_id=self.run_id, target_entity=basis, action=self.kind)

    @property
    def target(self) -> str:
        if self.entity == RULESET:
            return f"{self.item.get('repository') or 'org'}/{self.item.get('name')}"
        return self.name

    @property
    def ref(self) -> str:
        return f"{self.entity}:{self.target}"


def _operations(skill: Skill) -> TargetOperations:
    ops = skill.front_matter.operations
    if ops is None:
        raise ConfigError(f"{skill.ref} declares no operations")
    return ops


def _name(item: Mapping[str, Any], ops: TargetOperations, fallback: str) -> str:
    value = item.get(ops.rename.paths[0]) if ops.rename is not None else None
    return value if isinstance(value, str) else fallback


# What an answer does: the classes that need no answer, then the chosen option's effect.
def _effect(item: ReconcileItem, skill: Skill) -> str:
    if item.classification == "absent":
        return "create"
    if item.classification in ("identical", "equivalent"):
        return "reuse"
    if item.choice is None:
        return "unanswered"
    if item.classification == "drift":
        return "update_existing" if item.choice == "reapply" else "reuse"
    options = {o.key: o.effect for o in skill.front_matter.conflict_options}
    return options.get(item.choice, "unanswered")


@dataclass(slots=True)
class _Plan:
    run_id: str
    ops: list[_Op] = field(default_factory=list)
    # (entity, name) -> ("op", operation id) | ("exists", "") | ("gone", why)
    objects: dict[tuple[str, str], tuple[str, str]] = field(default_factory=dict)
    renamed: dict[tuple[str, str], str] = field(default_factory=dict)
    dropped: list[DroppedOp] = field(default_factory=list)

    def drop(self, op: _Op, why: str) -> None:
        self.ops.remove(op)
        self.dropped.append(DroppedOp(entity=op.entity, target=op.target, kind=op.kind, why=why))
        if op.applies_to != OBJECT:
            return
        self.objects[(op.entity, op.origin)] = ("gone", f"is dropped ({why})")
        for child in [o for o in self.ops if o.parent == op.operation_id]:
            self.drop(child, f"its {op.entity} is dropped")


_GONE = {
    "none": "a human chose to skip",
    "unanswered": "its conflict is not answered",
    "left_out": "a human chose to leave out",
}


# A source option's fields on the desired object (ADR-070): the human's answer, or the default.
def _answered(item: dict[str, Any], skill: Skill, choice: str | None) -> dict[str, Any]:
    options = skill.front_matter.source_options
    if options is None or not item.get(options.when):
        return item
    chosen = next((o for o in options.options if o.key == choice), options.default)
    return {**item, **chosen.sets}


def _object(
    plan: _Plan,
    desired: DesiredObject,
    item: ReconcileItem,
    skill: Skill,
    choice: str | None,
    left_out: bool = False,
) -> None:
    ops = _operations(skill)
    effect = "left_out" if left_out else _effect(item, skill)
    name = _name(desired.item, ops, item.key)
    if effect in ("none", "unanswered", "left_out"):
        why = _GONE[effect]
        plan.objects[(item.entity, name)] = ("gone", why)
        gone = _Op(plan.run_id, item.entity, item.key, name, "create", ops.level,
                   dict(desired.item), OBJECT)  # fmt: skip
        plan.dropped.append(
            DroppedOp(entity=item.entity, target=gone.target, kind="create", why=why)
        )
        return
    if effect == "reuse":
        plan.objects[(item.entity, name)] = ("exists", "")
        return
    body = _answered(dict(desired.item), skill, choice)
    if effect == "create_renamed" and ops.rename is not None:
        for path in ops.rename.paths:
            body[path] = name + ops.rename.suffix
        plan.renamed[(item.entity, name)] = name + ops.rename.suffix
    decision = (
        reconcile_decision_id(item.entity, item.key) if item.classification in DECIDED else None
    )

    def op(kind: str, level: int, applies_to: str, payload: dict[str, Any]) -> _Op:
        made = _Op(plan.run_id, item.entity, item.key, _name(payload, ops, name), kind, level,
                   payload, applies_to, origin=name, decision=decision,
                   sources=desired.sources)  # fmt: skip
        plan.ops.append(made)
        return made

    kind = "update" if effect == "update_existing" else "create"
    if kind == "create":
        kind = next((v.kind for v in ops.variants if body.get(v.when)), kind)
    main = op(kind, ops.level, OBJECT, body)
    if effect == "replace":
        first = op("delete", ops.level, "delete", dict(desired.item))
        main.after.add((first.operation_id, "reference", f"replaces the existing {name}"))
    plan.objects[(item.entity, name)] = ("op", main.operation_id)
    made: dict[str, _Op] = {}
    for follow in ops.follow:
        if follow.when is not None and not body.get(follow.when):
            continue
        if follow.unless is not None and body.get(follow.unless):
            continue
        extra = op(follow.kind, follow.level, follow.kind, body)
        extra.parent, extra.when = main.operation_id, follow.when
        if follow.before:
            main.after.add((extra.operation_id, "reference", f"before its {item.entity}"))
        else:
            extra.after.add((main.operation_id, "reference", f"after its {item.entity}"))
        for earlier in follow.after:
            if earlier in made:
                extra.after.add((made[earlier].operation_id, "reference", f"after {earlier}"))
        made[follow.kind] = extra


# One object an operation names: where, and whether the path reads a list (an element can be
# left out) or a single value (the operation cannot run without it).
@dataclass(frozen=True, slots=True)
class _Need:
    entity: str
    value: str
    type: EdgeType
    path: str
    listed: bool


# Read once, from the operation as desired: what it names, then the names a human changed.
def _needs(plan: _Plan, op: _Op, skill: Skill) -> list[_Need]:
    found = []
    for reference in _operations(skill).references:
        if reference.applies_to != op.applies_to:
            continue
        listed = "[*]" in reference.path or reference.path.endswith(".*")
        for value in values(op.item, reference.path):
            found.append(_Need(reference.entity, value, reference.type, reference.path, listed))
            new = plan.renamed.get((reference.entity, value))
            if new is not None:
                op.item = renamed(op.item, reference.path, value, new)
    return found


# The item without the element a listed reference names: "a[*].b" drops the items of list a
# whose b is the name; "a.*" drops the key from mapping a.
def _without(item: dict[str, Any], path: str, name: str) -> dict[str, Any]:
    if path.endswith(".*"):
        field_ = path.removesuffix(".*")
        mapping = item.get(field_)
        if not isinstance(mapping, dict):
            return item
        return {**item, field_: {k: v for k, v in mapping.items() if k != name}}
    head, _, key = path.partition("[*].")
    rows = item.get(head)
    if not key or "." in key or not isinstance(rows, list):
        raise ConfigError(f"reference path {path!r} cannot leave out one element")
    return {**item, head: [r for r in rows if not (isinstance(r, dict) and r.get(key) == name)]}


def _settle(plan: _Plan, op: _Op, needs: list[_Need]) -> str | None:
    for need in list(needs):
        state, detail = plan.objects.get((need.entity, need.value), ("missing", ""))
        if state == "op":
            op.after.add((detail, need.type, f"needs {need.entity} {need.value}"))
            continue
        if state == "exists":
            continue
        which = "the plan does not hold" if state == "missing" else detail
        why = f"needs {need.entity} {need.value}, which {which}"
        if not need.listed:
            return why
        needs.remove(need)
        current = plan.renamed.get((need.entity, need.value), need.value)
        op.item = _without(op.item, need.path, current)
        if op.when is not None and not op.item.get(op.when):
            return why
        plan.dropped.append(DroppedOp(entity=op.entity, target=f"{op.target} -> {need.value}",
                                      kind=op.kind, why=why))  # fmt: skip
    return None


def _references(plan: _Plan, skills: Mapping[str, Skill]) -> None:
    needs = {id(op): _needs(plan, op, skills[op.entity]) for op in plan.ops if op.entity in skills}
    pending = True
    while pending:
        pending = False
        for op in list(plan.ops):
            why = _settle(plan, op, needs.get(id(op), []))
            if why is not None and op in plan.ops:
                plan.drop(op, why)
                pending = True
                break


def _sorted(ops: Sequence[_Op]) -> list[_Op]:
    by_id = {op.operation_id: op for op in ops}
    waiting = {op.operation_id: {b for b, _, _ in op.after if b in by_id} for op in ops}
    for op in ops:
        for before in waiting[op.operation_id]:
            if by_id[before].level > op.level:
                earlier = by_id[before]
                raise ConfigError(
                    f"plan: {op.ref} at L{op.level} needs {earlier.ref} at L{earlier.level}"
                )

    def slot(op: _Op) -> tuple[int, str, str, str, str]:
        return (op.level, op.entity, op.target, op.kind, op.operation_id)

    ready = [slot(op) for op in ops if not waiting[op.operation_id]]
    done: list[_Op] = []
    while ready:
        first = min(ready)
        ready.remove(first)
        current = first[-1]
        done.append(by_id[current])
        for op in ops:
            if current in waiting[op.operation_id]:
                waiting[op.operation_id].discard(current)
                if not waiting[op.operation_id]:
                    ready.append(slot(op))
    if len(done) != len(ops):
        raise ConfigError(f"plan: cycle: {' -> '.join(_cycle(by_id, waiting))}")
    return done


# One cycle among the operations left waiting, from its first object by name.
def _cycle(by_id: Mapping[str, _Op], waiting: Mapping[str, set[str]]) -> list[str]:
    current = min((k for k, v in waiting.items() if v), key=lambda k: by_id[k].ref)
    path: list[str] = []
    while current not in path:
        path.append(current)
        current = min(waiting[current], key=lambda k: by_id[k].ref)
    loop = path[path.index(current) :]
    first = min(range(len(loop)), key=lambda n: by_id[loop[n]].ref)
    loop = loop[first:] + loop[:first]
    return [by_id[i].ref for i in [*loop, loop[0]]]


def _invites(
    plan: _Plan,
    links: Iterable[IdentityLink],
    skills: Mapping[str, Skill],
    teams: Mapping[str, Sequence[str]],
    left_out: Collection[tuple[str, str]],
) -> None:
    skill = skills.get(INVITATION)
    if skill is None:
        return
    level = _operations(skill).level
    for link in links:
        if link.decision != "pending_invite" or link.target.invite is None:
            continue
        if (INVITATION, link.identity_id) in left_out:
            plan.dropped.append(DroppedOp(entity=INVITATION, target=link.identity_id,
                                          kind="invite", why=_GONE["left_out"]))  # fmt: skip
            continue
        name = link.target.github_login or link.identity_id
        item: dict[str, JsonValue] = {
            "identity_id": link.identity_id, "invite": link.target.invite,
            "github_login": link.target.github_login,
            "teams": list(teams.get(link.identity_id, ())),
        }  # fmt: skip
        plan.ops.append(_Op(plan.run_id, INVITATION, link.identity_id, name, "invite", level,
                            item, OBJECT, origin=name, sources=(link.identity_id,)))  # fmt: skip


def build_dag(
    run_id: str,
    desired: Sequence[DesiredObject],
    items: Sequence[ReconcileItem],
    skills: Mapping[str, Skill],
    invites: Iterable[IdentityLink] = (),
    invite_teams: Mapping[str, Sequence[str]] | None = None,
    answers: Mapping[tuple[str, str], str] | None = None,
    left_out: Collection[tuple[str, str]] = (),
) -> Dag:
    plan = _Plan(run_id)
    by_key: dict[tuple[str, str], DesiredObject] = {}
    for entity in sorted({d.entity for d in desired}):
        similarity = skills[entity].front_matter.similarity
        if similarity is None:
            raise ConfigError(f"{entity} is not a target skill")
        objects = [d for d in desired if d.entity == entity]
        for key, _, n in keyed([d.item for d in objects], similarity):
            by_key[(entity, key)] = objects[n]
    for item in sorted(items, key=lambda i: (i.entity, i.key)):
        wanted = by_key.get((item.entity, item.key))
        if wanted is not None and item.classification != "orphan":
            choice = (answers or {}).get((item.entity, item.key))
            out = (item.entity, item.key) in left_out
            _object(plan, wanted, item, skills[item.entity], choice, out)
    _invites(plan, invites, skills, invite_teams or {}, left_out)
    _references(plan, skills)
    kept = {op.operation_id for op in plan.ops}
    operations = [
        PlannedOp(
            operation_id=op.operation_id, kind=op.kind, entity=op.entity, target=op.target,
            level=op.level, order=n, item=op.item, decision=op.decision, sources=op.sources,
            after=tuple(DagEdge(before=b, type=t, why=w)
                        for b, t, w in sorted(op.after) if b in kept),
        )
        for n, op in enumerate(_sorted(plan.ops))
    ]  # fmt: skip
    return Dag(operations, sorted(plan.dropped, key=lambda d: (d.entity, d.target, d.kind)))
