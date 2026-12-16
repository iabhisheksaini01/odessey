from collections.abc import Mapping
from pathlib import Path

from pydantic import JsonValue
from urmp_contracts.envelopes import Role
from urmp_contracts.errors import ConfigError
from urmp_contracts.skill_pack import MAPPINGS_DIR, SkillPack, ToolInfo, check_skills
from urmp_contracts.skills import Skill

from urmp_control.engines.mapping.dsl import (
    MapFile,
    MappingError,
    PathRef,
    Template,
    check_predicates,
    compile_text,
    load_map_file,
)
from urmp_control.engines.mapping.engine import run_rule_tests

# Pack-level mapping checks (doc 10, 3.3; ADR-026). A map lives in mappings/{source}__canonical
# (it reads one read tool of that provider) or mappings/canonical__{target} (it reads canonical
# entities and produces that target's state).
CANONICAL = "canonical"
FOLDER_RULE = "folder must be {source}__canonical or canonical__{target}"


def _direction(folder: str, map_file: MapFile, tools: Mapping[str, ToolInfo]) -> list[str]:
    source, separator, target = folder.partition("__")
    if not separator or (source == CANONICAL) == (target == CANONICAL):
        return [FOLDER_RULE]
    if source == CANONICAL:
        problems = []
        if map_file.from_ != CANONICAL:
            problems.append(f"maps in {folder} read {CANONICAL}")
        if map_file.to != target:
            problems.append(f"maps in {folder} go to {target}")
        return problems
    if map_file.to != CANONICAL:
        return [f"maps in {folder} go to {CANONICAL}"]
    info = tools.get(map_file.from_)
    if info is None:
        return [f"{map_file.from_} is not a gateway tool"]
    if info.role is not Role.READ:
        return [f"{map_file.from_} has role {info.role}, not read"]
    if map_file.from_.split(".")[0] != source:
        return [f"{map_file.from_} is not a {source} tool"]
    return []


def _map_problems(path: Path, tools: Mapping[str, ToolInfo], pack_version: str) -> list[str]:
    try:
        map_file = load_map_file(path)
    except ConfigError as error:
        return [str(error)]
    untested = [f"rule {rule.id} has no test" for rule in map_file.rules if not rule.tests]
    return [
        *_direction(path.parent.name, map_file, tools),
        *untested,
        *run_rule_tests(map_file, pack_version),
    ]


def check_mappings(pack: SkillPack, tools: Mapping[str, ToolInfo]) -> list[str]:
    problems: list[str] = []
    for path in pack.map_files:
        where = path.relative_to(pack.root).as_posix()
        problems += [f"{where}: {problem}" for problem in _map_problems(path, tools, pack.version)]
    return problems


def _expression_problems(where: str, text: JsonValue, names: frozenset[str] | None) -> list[str]:
    if not isinstance(text, str):
        return []
    try:
        node = compile_text(text)
    except MappingError as error:
        return [f"{where}: {error}"]
    refs = (node,) if isinstance(node, PathRef) else node.refs if isinstance(node, Template) else ()
    if names is None:
        return []
    unknown = sorted({ref.parts[0] for ref in refs if ref.parts and ref.parts[0] not in names})
    return [f"{where} reads {', '.join(unknown)}, which is not an input"] if unknown else []


def _extractor_problems(pack: SkillPack, skill: Skill) -> list[str]:
    extractor = skill.extractor
    if extractor is None:
        return []
    inputs = frozenset(extractor.inputs)
    problems = [
        problem
        for call in extractor.calls
        for name, value in call.args.items()
        for problem in _expression_problems(f"call {call.id} argument {name}", value, inputs)
    ]
    records = extractor.records
    try:
        check_predicates(records.where, context=False)
    except MappingError as error:
        problems.append(f"records where: {error}")
    for rule in skill.front_matter.unknowns:
        try:
            check_predicates(rule.where, context=False)
        except MappingError as error:
            problems.append(f"unknowns {rule.kind} where: {error}")
    ids = skill.front_matter.ids
    if ids is not None:
        problems += _expression_problems("ids scope", ids.scope, None)
        problems += _expression_problems("ids source_id", ids.source_id, None)
    path = pack.root / MAPPINGS_DIR / records.map
    if path not in pack.map_files:
        return [*problems, f"records map {records.map} is not in the pack"]
    map_file = load_map_file(path)
    tool = extractor.call(records.from_).tool
    if map_file.from_ != tool:
        problems.append(f"records map reads {map_file.from_}, but call {records.from_} is {tool}")
    missing = sorted({join.table for join in map_file.join.values()} - set(extractor.tables))
    if missing:
        problems.append(f"records map joins tables it does not build: {', '.join(missing)}")
    return problems


# A skill's extractor must call tools with its inputs and feed a source map of the pack that
# reads the call it maps (ADR-031).
def check_extractors(pack: SkillPack) -> list[str]:
    return [
        f"{ref}: extractor {problem}"
        for ref, skill in pack.skills.items()
        for problem in _extractor_problems(pack, skill)
    ]


# The whole check of doc 10, 3.3 for CI and control-plane startup. The gateway runs only the
# skill part at its startup; it has no use for maps.
def validate_skill_pack(pack: SkillPack, tools: Mapping[str, ToolInfo]) -> list[str]:
    return [*check_skills(pack, tools), *check_mappings(pack, tools), *check_extractors(pack)]
