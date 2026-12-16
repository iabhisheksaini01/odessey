import colorsys
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from pydantic import JsonValue

# Functions a map file may call (doc 10, 3.2; ADR-025). Each is pure: it reads its arguments and
# the run's lookup tables, never the clock, the network or randomness.

Tables = Mapping[str, Mapping[str, JsonValue]]
MIB = 1024 * 1024


class FunctionError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Function:
    fn: Callable[..., JsonValue]
    min_args: int
    max_args: int | None

    @property
    def arity(self) -> str:
        if self.max_args is None:
            return f"at least {self.min_args}"
        if self.max_args == self.min_args:
            return str(self.min_args)
        return f"{self.min_args} to {self.max_args}"


def _list(value: JsonValue, what: str) -> list[JsonValue]:
    if not isinstance(value, list):
        raise FunctionError(f"{what} must be a list")
    return value


# A key with no entry gives null, so a later schema check names the field that is missing.
def lookup(tables: Tables, table: JsonValue, key: JsonValue) -> JsonValue:
    if not isinstance(table, str) or table not in tables:
        raise FunctionError(f"no lookup table {table!r} in this run")
    rows = tables[table]
    if isinstance(key, list):
        return [rows.get(str(item)) if item is not None else None for item in key]
    return rows.get(str(key)) if key is not None else None


def first(_: Tables, *values: JsonValue) -> JsonValue:
    return next((value for value in values if value is not None), None)


def any_of(_: Tables, *values: JsonValue) -> JsonValue:
    return any(value is True for value in values)


# bits($.settings, 'allowSquash:squash', ...): the names whose keys are true, in argument order.
def bits(_: Tables, flags: JsonValue, *names: JsonValue) -> JsonValue:
    if flags is None:
        return None
    if not isinstance(flags, dict):
        raise FunctionError("bits reads a mapping of flags")
    chosen: list[JsonValue] = []
    for spec in names:
        if not isinstance(spec, str) or spec.count(":") != 1:
            raise FunctionError("bits names are 'key:name'")
        key, name = spec.split(":")
        if flags.get(key) is True and name not in chosen:
            chosen.append(name)
    return chosen


def only(_: Tables, values: JsonValue, *allowed: JsonValue) -> JsonValue:
    if values is None:
        return None
    return [value for value in _list(values, "only's first argument") if value in allowed]


def pluck(_: Tables, rows: JsonValue, field: JsonValue) -> JsonValue:
    if rows is None:
        return None
    if not isinstance(field, str):
        raise FunctionError("pluck takes a field name")
    picked: list[JsonValue] = []
    for row in _list(rows, "pluck's first argument"):
        if not isinstance(row, dict):
            raise FunctionError("pluck reads a list of mappings")
        picked.append(row.get(field))
    return picked


# CODEOWNERS has gitignore-style paths and no exclusions; every owner is an @handle.
def glob_to_codeowners(_: Tables, paths: JsonValue, owners: JsonValue) -> JsonValue:
    handles = _list(owners, "owners")
    if not handles or not all(isinstance(h, str) and h.startswith("@") for h in handles):
        raise FunctionError("every owner needs a GitHub @handle")
    lines: list[JsonValue] = []
    for path in _list(paths, "paths"):
        if not isinstance(path, str) or not path:
            raise FunctionError("paths must be non-empty strings")
        if path.startswith("!"):
            raise FunctionError("CODEOWNERS cannot express an exclusion path")
        lines.append(" ".join([path.replace(" ", "\\ "), *(str(h) for h in handles)]))
    return lines


# Canonical refs to GitHub ruleset ref_name patterns (fnmatch; ** crosses folders).
def fnmatch_ref(_: Tables, pattern: JsonValue) -> JsonValue:
    if not isinstance(pattern, str):
        raise FunctionError("fnmatch_ref takes a ref pattern")
    if pattern == "~default_branch":
        return "~DEFAULT_BRANCH"
    if pattern.endswith("/*"):
        return pattern[:-1] + "**/*"
    return pattern


def mib(_: Tables, size: JsonValue) -> JsonValue:
    if isinstance(size, bool) or not isinstance(size, int):
        raise FunctionError("mib takes a size in bytes")
    if size % MIB:
        raise FunctionError(f"{size} bytes is not a whole number of MiB")
    return size // MIB


# GitHub names (doc 10, 9.2; ADR-056): words of letters and digits, lowercase, joined by hyphens,
# as GitHub forms a team's slug.
def slug(_: Tables, text: JsonValue) -> JsonValue:
    if not isinstance(text, str):
        raise FunctionError("slug takes a name")
    found = "-".join(re.findall(r"[a-z0-9]+", text.lower()))
    if not found:
        raise FunctionError(f"{text!r} has no letters or digits to name")
    return found


# A missing value stays missing, so an optional field stays unset.
def trim_prefix(_: Tables, text: JsonValue, prefix: JsonValue) -> JsonValue:
    if text is None:
        return None
    if not isinstance(text, str) or not isinstance(prefix, str):
        raise FunctionError("trim_prefix takes a name and a prefix")
    return text.removeprefix(prefix)


def trim_suffix(_: Tables, text: JsonValue, suffix: JsonValue) -> JsonValue:
    if not isinstance(text, str) or not isinstance(suffix, str):
        raise FunctionError("trim_suffix takes a name and a suffix")
    return text.removesuffix(suffix) if text != suffix else text


# A name's slug, with the prefix's slug in front unless the name already starts with it; with no
# prefix (an org-level object), the name's slug alone.
def prefixed(tables: Tables, prefix: JsonValue, text: JsonValue) -> JsonValue:
    name = slug(tables, text)
    if prefix is None:
        return name
    head = slug(tables, prefix)
    if not isinstance(name, str) or not isinstance(head, str):
        raise FunctionError("prefixed takes names")
    return name if name == head or name.startswith(f"{head}-") else f"{head}-{name}"


# value, or null when it equals other: a team's parent, unless the team is that parent.
def unless_equal(_: Tables, value: JsonValue, other: JsonValue) -> JsonValue:
    return None if value == other else value


# Sandbox scenarios (doc 10, 11.3; ADR-065) render test inputs from a rule's form with these.
def _int(value: JsonValue, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise FunctionError(f"{what} takes whole numbers")
    return value


def plus(_: Tables, left: JsonValue, right: JsonValue) -> JsonValue:
    return _int(left, "plus") + _int(right, "plus")


def _outside(found: re.Match[str]) -> str:
    excluded = found.group(1)
    return next(c for c in "zyxwvu0123456789" if c not in excluded)


# GitHub states file size limits in MiB.
def mib_bytes(_: Tables, size: JsonValue) -> JsonValue:
    return _int(size, "mib_bytes") * MIB


# A path the glob matches: ** becomes one directory, * and ? a letter, a class its first member.
# Given a list, the first glob's.
def glob_example(_: Tables, glob: JsonValue) -> JsonValue:
    if isinstance(glob, list) and glob:
        glob = glob[0]
    if not isinstance(glob, str) or not glob:
        raise FunctionError("glob_example takes a glob or a list of globs")
    path = glob.replace("**/", "urmp/").replace("**", "urmp/x")
    path = re.sub(r"\[[!^]([^\]]*)\]", _outside, path)
    path = re.sub(r"\[([^\]])[^\]]*\]", r"\1", path)
    return path.replace("*", "x").replace("?", "x").lstrip("/")


HEX = re.compile(r"^#?([0-9a-fA-F]{6})$")


def _hsv(value: str, what: str) -> tuple[float, float, float]:
    found = HEX.match(value)
    if found is None:
        raise FunctionError(f"{what} is not a six-digit hex color")
    digits = found.group(1)
    red, green, blue = (int(digits[n : n + 2], 16) / 255 for n in (0, 2, 4))
    return colorsys.rgb_to_hsv(red, green, blue)


# Below this saturation a color reads as gray, whatever its hue.
GRAY_SATURATION = 0.2


def _hue_gap(a: float, b: float) -> float:
    gap = abs(a - b) % 1.0
    return min(gap, 1.0 - gap)


# nearest_color($.color, 'gray:6e7781', 'blue:0969da', ...): the name of the palette color a
# person would give the color (doc 10, 12.3; ADR-069): the nearest hue, or the palette's least
# saturated color for a grayish one. The palette is the map's data.
def nearest_color(_: Tables, color: JsonValue, *palette: JsonValue) -> JsonValue:
    if color is None:
        return None
    if not isinstance(color, str):
        raise FunctionError("nearest_color takes a hex color")
    if not palette:
        raise FunctionError("nearest_color needs a palette of name:hex entries")
    entries: list[tuple[str, tuple[float, float, float]]] = []
    for entry in palette:
        if not isinstance(entry, str) or ":" not in entry:
            raise FunctionError("nearest_color's palette entries are name:hex")
        name, _colon, hex_value = entry.partition(":")
        entries.append((name, _hsv(hex_value, f"palette color {name}")))
    hue, saturation, _value = _hsv(color, "nearest_color's color")
    if saturation < GRAY_SATURATION:
        return min(entries, key=lambda e: e[1][1])[0]
    colored = [e for e in entries if e[1][1] >= GRAY_SATURATION] or entries
    return min(colored, key=lambda e: _hue_gap(e[1][0], hue))[0]


def first_of(_: Tables, values: JsonValue) -> JsonValue:
    if values is None:
        return None
    items = _list(values, "first_of")
    return items[0] if items else None


# The first candidate the list leaves out, such as a merge method a rule does not allow; nothing
# when the list leaves none out or is absent (no limit set).
def other_than(_: Tables, values: JsonValue, *candidates: JsonValue) -> JsonValue:
    if values is None:
        return None
    present = _list(values, "other_than's first argument")
    return next((c for c in candidates if c not in present), None)


# A file path of exactly length characters, in directories of at most 50.
def path_of_length(_: Tables, length: JsonValue) -> JsonValue:
    size = _int(length, "path_of_length")
    if size < 1:
        raise FunctionError("path_of_length takes a length of at least 1")
    parts, left = [], size
    while left > 50:
        directory = min(50, left - 2)
        parts.append("d" * directory)
        left -= directory + 1
    parts.append("f" * left)
    return "/".join(parts)


FUNCTIONS: dict[str, Function] = {
    "lookup": Function(lookup, 2, 2),
    "first": Function(first, 1, None),
    "any_of": Function(any_of, 1, None),
    "bits": Function(bits, 2, None),
    "only": Function(only, 2, None),
    "pluck": Function(pluck, 2, 2),
    "glob_to_codeowners": Function(glob_to_codeowners, 2, 2),
    "fnmatch_ref": Function(fnmatch_ref, 1, 1),
    "mib": Function(mib, 1, 1),
    "slug": Function(slug, 1, 1),
    "trim_prefix": Function(trim_prefix, 2, 2),
    "trim_suffix": Function(trim_suffix, 2, 2),
    "prefixed": Function(prefixed, 2, 2),
    "unless_equal": Function(unless_equal, 2, 2),
    "plus": Function(plus, 2, 2),
    "mib_bytes": Function(mib_bytes, 1, 1),
    "glob_example": Function(glob_example, 1, 1),
    "path_of_length": Function(path_of_length, 1, 1),
    "first_of": Function(first_of, 1, 1),
    "nearest_color": Function(nearest_color, 2, None),
    "other_than": Function(other_than, 2, None),
}
