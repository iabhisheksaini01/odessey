from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from urmp_contracts.errors import ConfigError
from urmp_contracts.skill_pack import SkillPack

from urmp_control.engines.mapping.dsl import MapFile, load_map_file

# Pack coverage (doc 10, 3.5; ADR-028). An entity type is covered when the pack has, end to end:
# a source skill, a source map reading one of that skill's read tools, and either a target skill
# with a target map of the same name, or an explicit gap: an ending rule in the source map with
# lowering gap and no match or when, so every input not mapped before it is a recorded gap.
CANONICAL = "canonical"


@dataclass(frozen=True, slots=True)
class Requirement:
    label: str
    source: str
    target: str


@dataclass(frozen=True, slots=True)
class Coverage:
    label: str
    source: str
    target: str
    source_skill: bool
    source_maps: tuple[str, ...]
    target_skill: bool
    target_maps: tuple[str, ...]
    gap_rules: tuple[str, ...]

    # Target maps and gap rules are found only through source maps, which are found only through
    # the source skill's tools, so either one implies the source side is there.
    @property
    def covered(self) -> bool:
        return (self.target_skill and bool(self.target_maps)) or bool(self.gap_rules)


def _maps(pack: SkillPack) -> dict[Path, MapFile]:
    loaded: dict[Path, MapFile] = {}
    for path in pack.map_files:
        try:
            loaded[path] = load_map_file(path)
        except ConfigError as error:
            raise ConfigError(f"{path.relative_to(pack.root).as_posix()}: {error}") from None
    return loaded


def _gap_rules(map_file: MapFile) -> list[str]:
    return [
        rule.id
        for rule in map_file.rules
        if rule.lowering == "gap" and not rule.continue_ and not rule.match and not rule.when
    ]


def _one(
    pack: SkillPack,
    maps: dict[Path, MapFile],
    requirement: Requirement,
    source_provider: str,
    target_provider: str,
) -> Coverage:
    entities = {(s.front_matter.provider, s.front_matter.entity): s for s in pack.skills.values()}
    skill = entities.get((source_provider, requirement.source))
    tools = set(skill.tools.read_grants()) if skill is not None and skill.tools else set()
    sources = sorted(
        path
        for path, m in maps.items()
        if path.parent.name.endswith(f"__{CANONICAL}") and m.from_ in tools
    )
    target_folder = f"{CANONICAL}__{target_provider}"
    stems = {path.name for path in sources}
    targets = sorted(
        path for path in maps if path.parent.name == target_folder and path.name in stems
    )
    return Coverage(
        label=requirement.label,
        source=requirement.source,
        target=requirement.target,
        source_skill=skill is not None,
        source_maps=tuple(p.relative_to(pack.root).as_posix() for p in sources),
        target_skill=(target_provider, requirement.target) in entities,
        target_maps=tuple(p.relative_to(pack.root).as_posix() for p in targets),
        gap_rules=tuple(rule for path in sources for rule in _gap_rules(maps[path])),
    )


def check_coverage(
    pack: SkillPack,
    requirements: Sequence[Requirement],
    *,
    source_provider: str,
    target_provider: str,
) -> list[Coverage]:
    maps = _maps(pack)
    return [_one(pack, maps, r, source_provider, target_provider) for r in requirements]
