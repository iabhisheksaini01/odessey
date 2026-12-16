from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import BaseModel, JsonValue, ValidationError
from urmp_contracts.canonical.entity import CanonicalEntity, SourceRef
from urmp_contracts.digest import canonical_json, sha256_hex
from urmp_contracts.envelopes import ToolError
from urmp_contracts.errors import (
    ConfigError,
    ExtractionFailedError,
    InvalidIdError,
    describe_validation_error,
)
from urmp_contracts.ids import make_entity_id
from urmp_contracts.mapping_run import IssueKind, MappingIssue
from urmp_contracts.skills import (
    ExtractorCall,
    ExtractorTable,
    PrincipalRef,
    Skill,
    skill_output_model,
)

from urmp_control.engines.mapping.dsl import MapFile, MappingError, path_ref
from urmp_control.engines.mapping.engine import (
    MapContext,
    MapResult,
    Outcome,
    apply_mapping_rules,
    canonical_entity,
    index_rows,
    render,
    resolve,
    row_matches,
)
from urmp_control.gateway_client import ToolCaller, raise_if_retryable
from urmp_control.llm.types import JsonObject

# Runs a skill's deterministic extractor (doc 10, 7.1; ADR-031): its read calls go through the
# gateway with the caller's token, its tables and source map run in the mapping engine, and the
# records come out as the skill's output model. No model is involved.

Rows = list[dict[str, JsonValue]]


# A final error from a gateway call. It keeps the gateway's error, so the activity escalates
# by that code (SCOPE_DENIED stays SCOPE_DENIED) and not as a generic extraction failure
# (doc 10, 5.2; ADR-036).
class ToolRefusedError(ExtractionFailedError):
    def __init__(self, tool: str, error: ToolError) -> None:
        super().__init__(f"{tool}: {error.code}: {error.message}")
        self.tool_error = error


def _rows(skill: Skill, call: ExtractorCall, body: JsonObject) -> Rows:
    raise_if_retryable(call.tool, body)
    if body.get("status") == "error":
        raise ToolRefusedError(call.tool, ToolError.model_validate(body.get("error")))
    data = body.get("data")
    if data is None:
        # A response too large to return inline is an artifact: that volume is the bulk mode's.
        raise ExtractionFailedError(f"{call.tool} returned no inline data for {skill.ref}")
    rows = resolve(data, path_ref(call.rows).parts)
    # A read of one object, such as one project, is one row.
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ExtractionFailedError(f"{call.tool}: {call.rows} is not a list of objects")
    return [dict(row) for row in rows if isinstance(row, dict)]


def _text(value: JsonValue, what: str) -> str:
    if isinstance(value, bool) or not isinstance(value, str | int) or value == "":
        raise MappingError(f"{what} is not a string or number")
    return str(value)


# The canonical entities a principal names (canonical.entity.Principal).
PRINCIPAL_KINDS = ("identity", "group")


def _principal(ref: PrincipalRef, row: JsonValue, *, tenant: str, provider: str) -> JsonValue:
    kind = resolve(row, path_ref(ref.kind).parts)
    if kind not in PRINCIPAL_KINDS:
        raise MappingError(f"principal kind is {kind!r}, not identity or group")
    try:
        entity_id = make_entity_id(
            tenant=tenant,
            provider=provider,
            scope=_text(resolve(row, path_ref(ref.scope).parts), "principal scope"),
            entity=str(kind),
            source_id=_text(resolve(row, path_ref(ref.source_id).parts), "principal source id"),
        )
    except InvalidIdError as error:
        raise MappingError(str(error)) from None
    return {"kind": kind, "id": entity_id}


# A lookup table from a call's rows, keyed by a path. A principal table holds, per key, the
# {kind, id} of the identity or group record that entity's skill extracts.
def build_table(
    table: ExtractorTable, rows: Mapping[str, Rows], *, tenant: str, provider: str
) -> Mapping[str, JsonValue]:
    indexed = index_rows(rows[table.from_], table.key, unique=table.unique)
    ref = table.principal
    if ref is None:
        return indexed
    return {k: _principal(ref, row, tenant=tenant, provider=provider) for k, row in indexed.items()}


# What one extraction produced: the skill's output, the rules each record came from, and the
# items the maps did not turn into records (doc 10, 8.1; ADR-051).
@dataclass(frozen=True, slots=True)
class Extraction:
    output: BaseModel
    rules: Mapping[str, tuple[str, ...]]
    issues: tuple[MappingIssue, ...]


def item_key(row: Mapping[str, JsonValue], call: JsonValue, position: int) -> str:
    keyed = {"row": dict(row), "call": call, "position": position}
    return f"item_{sha256_hex(canonical_json(keyed))[:24]}"


def _issue(
    row: Mapping[str, JsonValue],
    call: JsonValue,
    position: int,
    result: MapResult,
    kind: IssueKind,
    detail: str = "",
    record_id: str | None = None,
) -> MappingIssue:
    return MappingIssue(
        item_key=item_key(row, call, position),
        kind=kind,
        source_signature=result.source_signature,
        detail=detail or None,
        item=dict(row),
        call=dict(call) if isinstance(call, dict) else {},
        emitted=dict(result.emit),
        record_id=record_id,
    )


# Used where any item the maps cannot record is a failure: the entity agent's fallback, whose
# output is records only.
async def extract_with_skill(
    skill: Skill,
    map_file: MapFile,
    scope: Mapping[str, str],
    tools: ToolCaller,
    *,
    tenant: str,
    pack_version: str,
    prefetched: Mapping[str, Rows] | None = None,
) -> BaseModel:
    extraction = await extract_mapped(
        skill, map_file, scope, tools, tenant=tenant, pack_version=pack_version,
        prefetched=prefetched,
    )  # fmt: skip
    # An item a map's unmapped form recorded is in the output; any other is not.
    lost = [issue for issue in extraction.issues if issue.record_id is None]
    if lost:
        kinds = sorted({issue.source_signature for issue in lost})
        raise ExtractionFailedError(
            f"{skill.ref}: {len(kinds)} kind(s) of item did not map: {', '.join(kinds)}"
        )
    return extraction.output


async def extract_mapped(
    skill: Skill,
    map_file: MapFile,
    scope: Mapping[str, str],
    tools: ToolCaller,
    *,
    tenant: str,
    pack_version: str,
    prefetched: Mapping[str, Rows] | None = None,
    context: Mapping[str, JsonValue] | None = None,
) -> Extraction:
    extractor = skill.extractor
    if extractor is None:
        raise ExtractionFailedError(f"{skill.ref} declares no extractor")
    missing = sorted(set(extractor.inputs) - set(scope))
    if missing:
        raise ConfigError(f"{skill.ref} extractor needs {', '.join(missing)}")
    task: dict[str, JsonValue] = dict(scope)
    rows: dict[str, Rows] = {}
    arguments: dict[str, JsonValue] = {}
    # A bulk job's rows replace its call's response; the other calls are made as usual (ADR-044).
    ready = prefetched or {}
    for call in extractor.calls:
        args = {name: render(value, task, {}) for name, value in call.args.items()}
        found = ready.get(call.id)
        rows[call.id] = (
            found if found is not None else _rows(skill, call, await tools.call(call.tool, args))
        )
        arguments[call.id] = args
    front = skill.front_matter
    try:
        tables = {
            name: build_table(table, rows, tenant=tenant, provider=front.provider)
            for name, table in extractor.tables.items()
        }
    except MappingError as error:
        raise ExtractionFailedError(f"{skill.ref} extractor tables: {error}") from None
    spec = extractor.records
    ids = front.ids
    if ids is None:
        raise ExtractionFailedError(f"{skill.ref} declares no ids")
    ctx = MapContext(pack_version, values=context or {}, tables=tables)
    entities: list[CanonicalEntity] = []
    rules: dict[str, tuple[str, ...]] = {}
    issues: list[MappingIssue] = []
    called = arguments[spec.from_]
    for row in (r for r in rows[spec.from_] if row_matches(spec.where, r)):
        results = apply_mapping_rules(map_file, row, ctx, called)
        # Ids may read the call's arguments, such as the project of a per-project numbering.
        bound = {**row, "call": called}
        for position, result in enumerate(results):
            if result.outcome is Outcome.FAILED:
                issues.append(
                    _issue(row, called, position, result, "mapping_failed", result.reason or "")
                )
                continue
            try:
                source_id = _text(render(ids.source_id, bound, tables), "source_id")
                # One row, several records (a policy with several scopes): each its position.
                if len(results) > 1:
                    source_id = f"{source_id}:{position}"
                entity_id = make_entity_id(
                    tenant=tenant,
                    provider=front.provider,
                    scope=_text(render(ids.scope, bound, tables), "scope"),
                    entity=str(front.canonical),
                    source_id=source_id,
                )
                source = SourceRef(provider=front.provider, ref=source_id, skill=skill.ref)
                entities.append(canonical_entity(result, entity_id=entity_id, source=source))
            except (MappingError, InvalidIdError) as error:
                # An unmapped result with no unmapped form cannot be recorded: it is unmapped,
                # not a bug. Anything else that does not render or validate is a bug in the map.
                unmapped = result.outcome is Outcome.UNMAPPED and not result.unmapped_form
                kind: IssueKind = "unmapped" if unmapped else "mapping_failed"
                detail = "" if unmapped else str(error)
                issues.append(_issue(row, called, position, result, kind, detail))
                continue
            rules[entity_id] = result.rules_applied
            # Recorded through the unmapped form: the record waits for a mapping (ADR-052).
            if result.outcome is Outcome.UNMAPPED:
                issues.append(
                    _issue(row, called, position, result, "unmapped", record_id=entity_id)
                )
    try:
        output = skill_output_model(front).model_validate(
            {"records": [entity.model_dump(mode="json") for entity in entities]}
        )
    except ValidationError as error:
        raise ExtractionFailedError(f"{skill.ref}: {describe_validation_error(error)}") from None
    return Extraction(output, rules, tuple(issues))
