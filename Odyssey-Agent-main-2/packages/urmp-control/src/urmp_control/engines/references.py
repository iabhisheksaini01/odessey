import re
from typing import Any

from urmp_contracts.errors import ConfigError

# Paths into a target object that name another object (a skill's operations.references): read by
# the org DAG for its edges and by the reconciler, which writes in renames the platform already
# made (ADR-057, ADR-069).
_PART = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(\[\*\])?$")


# The values a path names: dotted names, [*] for every item of a list, a trailing .* for keys.
def values(item: Any, path: str) -> list[str]:
    keys = path.endswith(".*")
    current: list[Any] = [item]
    for part in path.removesuffix(".*").split("."):
        match = _PART.match(part)
        if match is None:
            raise ConfigError(f"bad reference path {path!r}")
        nxt: list[Any] = []
        for value in current:
            child = value.get(match[1]) if isinstance(value, dict) else None
            if match[2]:
                nxt.extend(child if isinstance(child, list) else [])
            elif child is not None:
                nxt.append(child)
        current = nxt
    if keys:
        return [k for value in current if isinstance(value, dict) for k in value]
    return [v for v in current if isinstance(v, str)]


def renamed(value: Any, path: str, old: str, new: str) -> Any:
    if isinstance(value, list):
        return [renamed(v, path, old, new) for v in value]
    if not path:
        return new if value == old else value
    if not isinstance(value, dict):
        return value
    if path == "*":
        return {(new if k == old else k): v for k, v in value.items()}
    head, _, rest = path.partition(".")
    name = head.removesuffix("[*]")
    return {k: (renamed(v, rest, old, new) if k == name else v) for k, v in value.items()}
