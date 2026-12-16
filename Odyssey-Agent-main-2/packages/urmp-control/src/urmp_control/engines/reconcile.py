from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from urmp_contracts.digest import canonical_json
from urmp_contracts.errors import ConfigError
from urmp_contracts.reconcile import ADOPT, REAPPLY, DesiredObject, ReconcileItem, SourceAsk
from urmp_contracts.skills import Similarity, Skill
from urmp_contracts.target_snapshot import SnapshotEntry

from urmp_control.engines.references import renamed, values
from urmp_control.engines.similarity import equivalence, is_managed, key_values, normalized
from urmp_control.engines.snapshot import keyed

# Doc 10, 9.2's classifier (ADR-056). Pure: each desired object against what the snapshot found
# under the same target skill and key.
#   absent      nothing found by the key             -> create
#   identical   equal fingerprints                   -> skip
#   equivalent  an equivalence rule makes them equal -> skip, with a note
#   drift       found, ours by the marker, differs   -> a human: reapply (default) or adopt
#   conflict    found, not ours, differs             -> a human: the skill's conflict options
#   orphan      found, ours, nothing desired matches -> report; never deleted


# A readable name: the entity and the item's key values, with a numbered duplicate's number.
def _label(entity: str, key: str, item: dict[str, Any], similarity: Similarity) -> str:
    parts = []
    for value in key_values(item, similarity):
        if isinstance(value, list):
            parts.append(",".join(str(v) for v in value))
        elif value is not None:
            parts.append(str(value))
    number = key.rpartition("#")[2] if "]#" in key else ""
    return f"{entity}:{'/'.join(parts)}{f'#{number}' if number else ''}"


def _shown(value: Any) -> str:
    return value if isinstance(value, str) else canonical_json(value).decode("utf-8")


# What differs, field by field: a list by the items only on each side, a value by both values.
def difference(wanted: dict[str, Any], found: dict[str, Any], similarity: Similarity) -> str:
    left, right = normalized(wanted, similarity), normalized(found, similarity)
    notes = []
    for field in sorted(set(left) | set(right)):
        mine, theirs = left.get(field), right.get(field)
        if mine == theirs:
            continue
        if isinstance(mine, list) and isinstance(theirs, list):
            ours = {canonical_json(v) for v in mine}
            existing = {canonical_json(v) for v in theirs}
            notes.append(f"{field}: {len(existing - ours)} only on GitHub, "
                         f"{len(ours - existing)} only desired")  # fmt: skip
        elif isinstance(mine, dict) or isinstance(theirs, dict):
            notes.append(f"{field} differs")
        else:
            notes.append(f"{field}: GitHub {_shown(theirs)}, desired {_shown(mine)}")
    return "; ".join(notes)


def _similarity(skill: Skill) -> Similarity:
    if skill.front_matter.similarity is None:
        raise ConfigError(f"{skill.ref} is not a target skill")
    return skill.front_matter.similarity


def _options(classification: str, skill: Skill) -> dict[str, Any]:
    if classification == "drift":
        return {"options": (REAPPLY, ADOPT), "default": REAPPLY, "needs_reason": ()}
    choices = skill.front_matter.conflict_options
    return {
        "options": tuple(o.key for o in choices),
        "default": skill.front_matter.default_conflict_option(),
        "needs_reason": tuple(o.key for o in choices if o.needs_reason),
    }


def _item(base: dict[str, Any], classification: str, action: str, **more: Any) -> ReconcileItem:
    return ReconcileItem.model_validate(
        {**base, "classification": classification, "action": action, **more}
    )


def _one(
    desired: DesiredObject,
    key: str,
    digest: str,
    entry: SnapshotEntry | None,
    skill: Skill,
    created: bool,
) -> ReconcileItem:
    similarity = _similarity(skill)
    label = _label(desired.entity, key, desired.item, similarity)
    base: dict[str, Any] = {
        "entity": desired.entity, "key": key, "label": label, "sources": desired.sources,
    }  # fmt: skip
    if entry is None:
        return _item(base, "absent", "create")
    if entry.fingerprint == digest:
        return _item(base, "identical", "skip")
    notes = equivalence(desired.item, entry.item, similarity)
    if notes is not None:
        return _item(base, "equivalent", "skip", detail="; ".join(notes))
    detail = difference(desired.item, entry.item, similarity)
    ours = created or is_managed(entry.item, similarity)
    classification = "drift" if ours else "conflict"
    return _item(base, classification, "decide", detail=detail, **_options(classification, skill))


def _orphan(entry: SnapshotEntry, similarity: Similarity, created: bool) -> ReconcileItem:
    detail = ("ours: an earlier plan created it; nothing desired matches it" if created
              else "ours by its marker; nothing desired matches it")  # fmt: skip
    label = _label(entry.entity, entry.key, entry.item, similarity)
    base = {"entity": entry.entity, "key": entry.key, "label": label}
    return _item(base, "orphan", "report", detail=detail)


# The keys of the objects earlier approved plans of this tenant created (doc 10, 12.3; ADR-069):
# what this platform wrote is its own, whether or not the object can bear a marker.
def _created_keys(
    created: Iterable[tuple[str, Mapping[str, Any]]], skills: Mapping[str, Skill]
) -> set[tuple[str, str]]:
    by_entity: dict[str, list[Mapping[str, Any]]] = {}
    for entity, item in created:
        if entity in skills:
            by_entity.setdefault(entity, []).append(item)
    return {
        (entity, key)
        for entity, items in by_entity.items()
        for key, _, _ in keyed([dict(i) for i in items], _similarity(skills[entity]))
    }


# What a desired object is called once a conflict renames it (the skill's rename): an object of
# that name an earlier plan created is that object's, not an orphan (ADR-069).
def _renamed_keys(objects: Sequence[DesiredObject], skill: Skill) -> list[str]:
    ops = skill.front_matter.operations
    rename = ops.rename if ops is not None else None
    if rename is None:
        return []
    renamed = [
        {k: f"{v}{rename.suffix}" if k in rename.paths and isinstance(v, str) else v
         for k, v in o.item.items()}
        for o in objects
    ]  # fmt: skip
    return [key for key, _, _ in keyed(renamed, _similarity(skill))]


# Renames an earlier plan already made (ADR-069): a desired object whose renamed copy the
# platform created goes by that name, so what refers to it is compared under the new name.
def _with_renames(
    desired: Sequence[DesiredObject], skills: Mapping[str, Skill], ours: set[tuple[str, str]]
) -> list[DesiredObject]:
    made: dict[tuple[str, str], str] = {}
    for entity in sorted({d.entity for d in desired}):
        ops = skills[entity].front_matter.operations
        rename = ops.rename if ops is not None else None
        if rename is None:
            continue
        objects = [d for d in desired if d.entity == entity]
        for obj, key in zip(objects, _renamed_keys(objects, skills[entity]), strict=True):
            name = obj.item.get(rename.paths[0])
            if isinstance(name, str) and (entity, key) in ours:
                made[(entity, name)] = name + rename.suffix
    if not made:
        return list(desired)
    found = []
    for obj in desired:
        ops = skills[obj.entity].front_matter.operations
        item = dict(obj.item)
        for reference in ops.references if ops is not None else ():
            for value in values(item, reference.path):
                new = made.get((reference.entity, value))
                if new is not None:
                    item = renamed(item, reference.path, value, new)
        found.append(obj.model_copy(update={"item": item}))
    return found


def classify(
    desired: Sequence[DesiredObject],
    snapshot: Sequence[SnapshotEntry],
    skills: Mapping[str, Skill],
    created: Iterable[tuple[str, Mapping[str, Any]]] = (),
) -> list[ReconcileItem]:
    found = {(e.entity, e.key): e for e in snapshot}
    ours = _created_keys(created, skills)
    desired = _with_renames(desired, skills, ours)
    items: list[ReconcileItem] = []
    matched: set[tuple[str, str]] = set()
    for entity in sorted({d.entity for d in desired}):
        skill = skills[entity]
        objects = [d for d in desired if d.entity == entity]
        for key, digest, n in keyed([d.item for d in objects], _similarity(skill)):
            matched.add((entity, key))
            entry = found.get((entity, key))
            items.append(_one(objects[n], key, digest, entry, skill, (entity, key) in ours))
        matched |= {(entity, key) for key in _renamed_keys(objects, skill)
                    if (entity, key) in ours}  # fmt: skip
    for (entity, key), entry in sorted(found.items()):
        owner = skills.get(entity)
        if (entity, key) in matched or owner is None:
            continue
        similarity = _similarity(owner)
        if (entity, key) in ours or is_managed(entry.item, similarity):
            items.append(_orphan(entry, similarity, (entity, key) in ours))
    return items


# Doc 10, 12.3 (ADR-070): the desired objects a human chooses about before they are planned, by
# their skill's source options, when the target does not hold them yet.
def source_asks(
    desired: Sequence[DesiredObject], items: Sequence[ReconcileItem], skills: Mapping[str, Skill]
) -> tuple[SourceAsk, ...]:
    absent = {(i.entity, i.key): i for i in items if i.classification == "absent"}
    asks: list[SourceAsk] = []
    for entity in sorted({d.entity for d in desired}):
        options = skills[entity].front_matter.source_options
        if options is None:
            continue
        objects = [d for d in desired if d.entity == entity]
        for key, _, n in keyed([d.item for d in objects], _similarity(skills[entity])):
            item = absent.get((entity, key))
            if item is None or not objects[n].item.get(options.when):
                continue
            asks.append(SourceAsk(
                entity=entity, key=key, label=item.label, question=options.question,
                options=tuple(o.key for o in options.options), default=options.default.key,
                needs_reason=tuple(o.key for o in options.options if o.needs_reason),
                sources=objects[n].sources,
            ))  # fmt: skip
    return tuple(asks)
