import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from pydantic import BaseModel, JsonValue, ValidationError
from urmp_contracts.canonical.catalog import CATALOG
from urmp_contracts.canonical.entity import CanonicalEntity, SourceRef
from urmp_contracts.errors import describe_validation_error
from urmp_contracts.targets.github import RulesetFragment

from urmp_control.engines.mapping.dsl import (
    LOWERING_ORDER,
    RESERVED,
    Call,
    Const,
    DslLowering,
    In,
    MapFile,
    MappingError,
    MapRule,
    Node,
    PathRef,
    Template,
    compile_text,
    predicate,
)
from urmp_control.engines.mapping.functions import FUNCTIONS, FunctionError, Tables

# apply_mapping_rules (doc 10, 8.1; ADR-025): rules run in order; each match merges its emit,
# and a rule without continue ends evaluation. An input that no ending rule matches is
# UNMAPPED and goes to the Mapping Agent; one that cannot be rendered is FAILED. Nothing is
# dropped.


class Outcome(StrEnum):
    MAPPED = "mapped"
    UNMAPPED = "unmapped"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class MapContext:
    pack_version: str
    # Run facts for `when`, e.g. {"target": {"plan": "enterprise"}}.
    values: Mapping[str, JsonValue] = field(default_factory=dict)
    # Lookup and join tables, keyed by source id, e.g. repositories, identities.
    tables: Tables = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class MapResult:
    outcome: Outcome
    source_signature: str
    emit: dict[str, JsonValue]
    lowering: DslLowering | None = None
    rules_applied: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    reason: str | None = None
    # The map's unmapped form was applied, so the result can become a record.
    unmapped_form: bool = False


def _same(left: JsonValue, right: JsonValue) -> bool:
    # True == 1 in Python; a map that says true must not match the number 1.
    return type(left) is type(right) and left == right


def resolve(value: JsonValue, parts: tuple[str, ...]) -> JsonValue:
    for part in parts:
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def _test(operator: str, operand: JsonValue, value: JsonValue) -> bool:
    if operator == "in":
        return isinstance(operand, list) and any(_same(value, item) for item in operand)
    if operator == "not_in":
        return isinstance(operand, list) and not any(_same(value, item) for item in operand)
    if operator == "regex":
        return (
            isinstance(value, str) and isinstance(operand, str) and bool(re.search(operand, value))
        )
    if operator == "exists":
        return (value is not None) is operand
    if operator == "empty":
        return (value is None or value in ("", [], {})) is operand
    if operator == "contains":
        return isinstance(value, list) and any(_contains(item, operand) for item in value)
    if operator == "gt":
        if isinstance(value, bool) or not isinstance(value, int | float):
            return False
        return isinstance(operand, int) and value > operand
    return _same(value, operand)


# A mapping operand matches an item that has all of its keys with the same values.
def _contains(item: JsonValue, operand: JsonValue) -> bool:
    if isinstance(operand, dict):
        return isinstance(item, dict) and all(
            key in item and _same(item[key], value) for key, value in operand.items()
        )
    return _same(item, operand)


def _key_parts(key: str) -> tuple[str, ...]:
    return tuple(key.split(".")[1:]) if key.startswith("$.") else (key,)


def row_matches(predicates: Mapping[str, JsonValue], item: JsonValue) -> bool:
    return all(
        _test(*predicate(spec), resolve(item, _key_parts(key))) for key, spec in predicates.items()
    )


def matches(rule: MapRule, item: JsonValue, values: Mapping[str, JsonValue]) -> bool:
    for key, spec in rule.match.items():
        if not _test(*predicate(spec), resolve(item, _key_parts(key))):
            return False
    for key, spec in rule.when.items():
        if not _test(*predicate(spec), resolve(dict(values), tuple(key.split(".")))):
            return False
    return True


def _evaluate(node: Node, item: JsonValue, tables: Tables) -> JsonValue:
    if isinstance(node, PathRef):
        return resolve(item, node.parts)
    if isinstance(node, Const):
        return node.value
    if isinstance(node, In):
        container = _evaluate(node.container, item, tables)
        needle = _evaluate(node.item, item, tables)
        if isinstance(container, str):
            return isinstance(needle, str) and needle in container
        return isinstance(container, list) and any(_same(needle, x) for x in container)
    if isinstance(node, Call):
        args = [_evaluate(arg, item, tables) for arg in node.args]
        try:
            return FUNCTIONS[node.name].fn(tables, *args)
        except FunctionError as error:
            raise MappingError(f"{node.name}: {error}") from None
    return _fill(node, item)


def _fill(template: Template, item: JsonValue) -> str:
    text = template.text
    for ref in template.refs:
        value = resolve(item, ref.parts)
        if value is None or isinstance(value, bool | list | dict):
            name = "$." + ".".join(ref.parts)
            raise MappingError(f"{name} has no text value for {template.text!r}")
        text = text.replace("$." + ".".join(ref.parts), str(value), 1)
    return text


# A key whose value renders to null is left out, so the output model's default (or its
# required-field error) applies.
def render(value: JsonValue, item: JsonValue, tables: Tables) -> JsonValue:
    if isinstance(value, str):
        return _evaluate(compile_text(value), item, tables)
    if isinstance(value, list):
        return [render(entry, item, tables) for entry in value]
    if isinstance(value, dict):
        rendered = {key: render(entry, item, tables) for key, entry in value.items()}
        return {key: entry for key, entry in rendered.items() if entry is not None}
    return value


def _merge(base: JsonValue, extra: JsonValue, where: str) -> JsonValue:
    if isinstance(base, dict) and isinstance(extra, dict):
        merged = dict(base)
        for key, value in extra.items():
            merged[key] = _merge(base[key], value, f"{where}.{key}") if key in base else value
        return merged
    if isinstance(base, list) and isinstance(extra, list):
        return [*base, *extra]
    if _same(base, extra):
        return base
    raise MappingError(f"two rules set {where.lstrip('.')} to different values")


def _merge_emit(emit: dict[str, JsonValue], extra: JsonValue) -> dict[str, JsonValue]:
    merged = _merge(emit, extra, "")
    if not isinstance(merged, dict):
        raise MappingError("emit must render to a mapping")
    return merged


def _worse(current: DslLowering | None, new: DslLowering | None) -> DslLowering | None:
    if current is None or new is None:
        return current or new
    return max(current, new, key=LOWERING_ORDER.index)


def _signature(map_file: MapFile, item: JsonValue, tables: Tables) -> str:
    try:
        return str(render(map_file.signature, item, tables))
    except MappingError:
        return map_file.signature


def _bind(
    map_file: MapFile, item: Mapping[str, JsonValue], ctx: MapContext, call: JsonValue
) -> list[dict[str, JsonValue]]:
    bound_names = [*([map_file.each.as_] if map_file.each else []), *map_file.join, *RESERVED]
    taken = sorted(name for name in bound_names if name in item)
    if taken:
        raise MappingError(f"the input already has {', '.join(taken)}, which the map binds")
    base: dict[str, JsonValue] = {**item, "call": call, "context": dict(ctx.values)}
    objects = [base]
    if map_file.each is not None:
        elements = resolve(base, tuple(map_file.each.path.split(".")[1:]))
        if not isinstance(elements, list) or not elements:
            raise MappingError(f"{map_file.each.path} has no elements to map")
        objects = [{**base, map_file.each.as_: element} for element in elements]
    for obj in objects:
        for name, join in map_file.join.items():
            key = resolve(obj, tuple(join.key.split(".")[1:]))
            rows = ctx.tables.get(join.table)
            if rows is None:
                raise MappingError(f"no {join.table} table to join {name}")
            if key is not None and str(key) not in rows and not join.optional:
                raise MappingError(f"{join.table} has no entry for {join.key}")
            obj[name] = rows.get(str(key)) if key is not None else None
    return objects


def _apply(map_file: MapFile, obj: dict[str, JsonValue], ctx: MapContext) -> MapResult:
    signature = _signature(map_file, obj, ctx.tables)
    emit: dict[str, JsonValue] = {}
    lowering: DslLowering | None = None
    applied: list[str] = []
    requires: list[str] = []
    notes: list[str] = []
    ended = False
    for rule in map_file.rules:
        if not matches(rule, obj, ctx.values):
            continue
        try:
            emit = _merge_emit(emit, render(rule.emit, obj, ctx.tables))
            requires += [str(render(text, obj, ctx.tables)) for text in rule.requires]
            notes += [str(render(text, obj, ctx.tables)) for text in rule.notes]
        except MappingError as error:
            return MapResult(Outcome.FAILED, signature, {}, reason=f"{rule.id}: {error}")
        lowering = _worse(lowering, rule.lowering)
        applied.append(f"{rule.id}@{ctx.pack_version}")
        if not rule.continue_:
            ended = True
            break
    mapped = ended and lowering is not DslLowering.UNMAPPED
    form = not mapped and map_file.unmapped is not None
    if form and map_file.unmapped is not None:
        try:
            extra = render(map_file.unmapped, {**obj, "signature": signature}, ctx.tables)
            emit = _merge_emit(emit, extra)
        except MappingError as error:
            return MapResult(Outcome.FAILED, signature, {}, reason=f"unmapped form: {error}")
    return MapResult(
        Outcome.MAPPED if mapped else Outcome.UNMAPPED,
        signature,
        emit,
        lowering,
        tuple(applied),
        tuple(requires),
        tuple(notes),
        unmapped_form=form,
    )


# One result per input, or per element of the map's `each` list. `call` is the arguments of
# the tool call that returned the input (for example the project of a policy list).
def apply_mapping_rules(
    map_file: MapFile,
    item: Mapping[str, JsonValue],
    ctx: MapContext,
    call: JsonValue = None,
) -> list[MapResult]:
    try:
        objects = _bind(map_file, item, ctx, call)
    except MappingError as error:
        signature = _signature(map_file, {**item, "call": call}, ctx.tables)
        return [MapResult(Outcome.FAILED, signature, {}, reason=str(error))]
    return [_apply(map_file, obj, ctx) for obj in objects]


# Builds a join or lookup table from tool output or earlier results, keyed by a path.
def index_rows(
    rows: Iterable[Mapping[str, JsonValue]], key: str, *, unique: bool = False
) -> dict[str, JsonValue]:
    parts = tuple(key.split(".")[1:])
    table: dict[str, JsonValue] = {}
    for row in rows:
        found = resolve(dict(row), parts)
        if found is None:
            raise MappingError(f"a row has no {key}")
        name = str(found)
        if unique:
            if name in table:
                raise MappingError(f"more than one row for {name}")
            table[name] = dict(row)
            continue
        group = table.setdefault(name, [])
        if isinstance(group, list):
            group.append(dict(row))
    return table


def _mapped(result: MapResult) -> dict[str, JsonValue]:
    recordable = result.outcome is Outcome.UNMAPPED and result.unmapped_form
    if result.outcome is not Outcome.MAPPED and not recordable:
        raise MappingError(f"{result.source_signature} is {result.outcome}, not mapped")
    return dict(result.emit)


# Validates a source map's output as its catalog entity (doc 10, 8.1 step 5). A failure is a
# bug in the map: the caller marks the entity mapping_failed.
def canonical_entity(result: MapResult, *, entity_id: str, source: SourceRef) -> CanonicalEntity:
    emit = _mapped(result)
    name = emit.get("entity")
    model = CATALOG.get(name) if isinstance(name, str) else None
    if model is None:
        raise MappingError(f"emit names no catalog entity: {name!r}")
    data: dict[str, JsonValue] = {**emit, "id": entity_id, "source": source.model_dump(mode="json")}
    # An unmapped record has no lowering until a mapping is approved.
    lowered = result.lowering not in (None, DslLowering.UNMAPPED)
    if "lowering" in model.model_fields and lowered and result.lowering is not None:
        data["lowering"] = result.lowering.value
    try:
        entity: CanonicalEntity = model.model_validate(data)
    except ValidationError as error:
        raise MappingError(f"{name}: {describe_validation_error(error)}") from None
    return entity


def github_fragment(result: MapResult) -> RulesetFragment:
    return github_object(result, RulesetFragment)


# A canonical__github map's emit as the GitHub object it describes (ADR-025, ADR-056).
def github_object[M: BaseModel](result: MapResult, model: type[M]) -> M:
    try:
        return model.model_validate(_mapped(result))
    except ValidationError as error:
        raise MappingError(f"github fragment: {describe_validation_error(error)}") from None


# Inline rule tests: each runs one rule on its input (doc 10, 3.2 `tests`).
def run_rule_tests(map_file: MapFile, pack_version: str) -> list[str]:
    problems: list[str] = []
    for rule in map_file.rules:
        for number, case in enumerate(rule.tests, start=1):
            where = f"{rule.id} test {number}"
            ctx = MapContext(pack_version, case.context, case.tables)
            obj: dict[str, JsonValue] = {"context": dict(case.context), **case.input}
            if matches(rule, obj, ctx.values) != case.matches:
                problems.append(f"{where}: expected {'a' if case.matches else 'no'} match")
                continue
            if not case.matches:
                continue
            try:
                emit = render(rule.emit, obj, ctx.tables)
            except MappingError as error:
                problems.append(f"{where}: {error}")
                continue
            if emit != case.emit:
                problems.append(f"{where}: emitted {emit}, expected {case.emit}")
    return problems
