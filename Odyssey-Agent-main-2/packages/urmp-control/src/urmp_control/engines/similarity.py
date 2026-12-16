import re
from collections.abc import Callable, Iterator
from typing import Any

from urmp_contracts.digest import canonical_json, sha256_digest
from urmp_contracts.skills import Similarity

# How a target skill's similarity spec reads an object (doc 10, 9.1; ADR-055): the snapshot keys
# and fingerprints with it, and the reconciler (9.2) compares with it. A path is dotted names; a
# name may end in [*] (every item of a list) or [n] (one item).
_SEGMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(?:\[(\*|\d+)\])?$")


# Snapshot objects are JSON, so lists and objects are all a copy needs to follow.
def _copied(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _copied(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_copied(v) for v in value]
    return value


def _segments(path: str) -> list[tuple[str, str | None]]:
    found = []
    for part in path.split("."):
        match = _SEGMENT.match(part)
        if match is None:
            raise ValueError(f"bad similarity path {path!r}")
        found.append((match[1], match[2]))
    return found


# Every container a path's last name lives in, with that name.
def _parents(value: Any, path: str) -> Iterator[tuple[dict[str, Any], str]]:
    *head, (last, index) = _segments(path)
    if index is not None:
        raise ValueError(f"similarity path {path!r} must end in a name")
    current: list[Any] = [value]
    for name, at in head:
        nxt: list[Any] = []
        for item in current:
            child = item.get(name) if isinstance(item, dict) else None
            if at is None:
                nxt.append(child)
            elif isinstance(child, list):
                nxt.extend(child if at == "*" else child[int(at) : int(at) + 1])
        current = nxt
    yield from ((item, last) for item in current if isinstance(item, dict))


def _value(value: Any, path: str) -> Any:
    return next((parent.get(name) for parent, name in _parents(value, path)), None)


def _sort(value: Any, path: str) -> None:
    list_path, _, field = path.partition("[*].")
    for parent, name in _parents(value, list_path):
        items = parent.get(name)
        if not isinstance(items, list):
            continue
        if field:
            parent[name] = sorted(items, key=lambda i: canonical_json(_value(i, field)))
        else:
            parent[name] = sorted(items, key=canonical_json)


def normalized(item: dict[str, Any], similarity: Similarity) -> dict[str, Any]:
    found: dict[str, Any] = _copied(item)
    for path in similarity.ignore_fields:
        for parent, name in list(_parents(found, path)):
            parent.pop(name, None)
    for step in similarity.normalize:
        if step.sort is not None:
            _sort(found, step.sort)
        for path, default in (step.default or {}).items():
            for parent, name in _parents(found, path):
                parent.setdefault(name, _copied(default))
    return found


def fingerprint(item: dict[str, Any], similarity: Similarity) -> str:
    return sha256_digest(canonical_json(normalized(item, similarity)))


def key_values(item: dict[str, Any], similarity: Similarity) -> list[Any]:
    return [_value(item, path) for path in similarity.identity_key]


def target_key(item: dict[str, Any], similarity: Similarity) -> str:
    return canonical_json(key_values(item, similarity)).decode("utf-8")


def _keys(value: Any) -> list[bytes]:
    return [canonical_json(item) for item in value]


def _text(value: Any) -> str:
    return value if isinstance(value, str) else canonical_json(value).decode("utf-8")


def _superset(wanted: Any, found: Any) -> str | None:
    if not (isinstance(wanted, list) and isinstance(found, list)):
        return None
    if not set(_keys(wanted)) <= set(_keys(found)):
        return None
    extra = [_text(item) for item in found if canonical_json(item) not in _keys(wanted)]
    return f"superset (extra: {', '.join(extra)})"


def _extra_keys(wanted: Any, found: Any) -> str | None:
    if not (isinstance(wanted, dict) and isinstance(found, dict)):
        return None
    if not all(k in found and found[k] == v for k, v in wanted.items()):
        return None
    return f"extra keys ({', '.join(sorted(set(found) - set(wanted)))})"


def _case_insensitive(wanted: Any, found: Any) -> str | None:
    same = isinstance(wanted, str) and isinstance(found, str) and wanted.lower() == found.lower()
    return "differs only in case" if same else None


# Each rule's relaxation: the note it makes when it holds, or None.
_RELAX: dict[str, Callable[[Any, Any], str | None]] = {
    "superset": _superset,
    "extra_keys": _extra_keys,
    "case_insensitive": _case_insensitive,
}


# Two objects that differ but count as the same under the skill's equivalence rules, with a note
# per rule that applied; None when they still differ.
def equivalence(
    wanted: dict[str, Any], found: dict[str, Any], similarity: Similarity
) -> list[str] | None:
    left, right = normalized(wanted, similarity), normalized(found, similarity)
    notes = []
    for rule in similarity.equivalent:
        desired, existing = _value(left, rule.path), _value(right, rule.path)
        note = None if desired == existing else _RELAX[rule.kind](desired, existing)
        if note is None:
            continue
        notes.append(f"{rule.path}: {note}")
        for parent, name in _parents(right, rule.path):
            parent[name] = _copied(desired)
    return notes if left == right else None


def is_managed(item: dict[str, Any], similarity: Similarity) -> bool:
    marker = similarity.managed
    if marker is None:
        return False
    value = _value(item, marker.path)
    if marker.prefix is not None:
        return isinstance(value, str) and value.startswith(marker.prefix)
    return bool(value == marker.equals)
