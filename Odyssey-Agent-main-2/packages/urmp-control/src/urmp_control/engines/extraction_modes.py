from dataclasses import dataclass

from pydantic import JsonValue
from urmp_contracts.discovery import ExtractionMode, ModeSource
from urmp_contracts.skills import ExtractMode, Skill, SkillVolume

from urmp_control.engines.mapping.dsl import path_ref
from urmp_control.engines.mapping.engine import resolve

# The volume rule of doc 10, 7.1 (ADR-044), as pure functions. The domain supervisor proposes a
# mode per invocation; the rule keeps it when the skill supports it and the probe's count is
# within the mode's limit, and otherwise picks the declared mode, or the heaviest the volume
# allows. Past inline_max only bulk runs; a skill without bulk then runs inline, flagged.
HEAVIEST_FIRST = (ExtractMode.BULK, ExtractMode.DETERMINISTIC, ExtractMode.AGENTIC)


@dataclass(frozen=True, slots=True)
class ModeChoice:
    mode: ExtractionMode
    source: ModeSource
    reason: str | None


MODES: dict[ExtractMode, ExtractionMode] = {
    ExtractMode.AGENTIC: "agentic",
    ExtractMode.DETERMINISTIC: "deterministic",
    ExtractMode.BULK: "bulk",
}


def _mode(mode: ExtractMode) -> ExtractionMode:
    return MODES[mode]


def allowed_modes(skill: Skill, count: int | None) -> frozenset[ExtractMode]:
    return _allowed(skill, count)[0]


# The modes the count allows, and why the others are out.
def _allowed(skill: Skill, count: int | None) -> tuple[frozenset[ExtractMode], str | None]:
    supported = skill.modes()
    volume = skill.front_matter.volume
    if volume is None or count is None:
        return supported, None
    if count > volume.inline_max:
        why = f"volume {count} is over inline_max {volume.inline_max}"
        return supported & {ExtractMode.BULK}, why
    if count > volume.agentic_max:
        why = f"volume {count} is over agentic_max {volume.agentic_max}"
        return supported - {ExtractMode.AGENTIC}, why
    return supported, None


def _ruled(skill: Skill, allowed: frozenset[ExtractMode]) -> ExtractMode:
    declared = skill.front_matter.extract_mode
    if declared is not None and declared in allowed:
        return declared
    for mode in HEAVIEST_FIRST:
        if mode in allowed:
            return mode
    raise ValueError(f"{skill.ref} supports no extraction mode")


def choose_mode(
    skill: Skill, proposed: ExtractionMode | None, count: int | None, reason: str | None
) -> ModeChoice:
    allowed, why = _allowed(skill, count)
    if proposed is not None and ExtractMode(proposed) in allowed:
        return ModeChoice(proposed, "agent", reason)
    if not allowed:
        # Past inline_max with no bulk mode: inline is all there is, and a human should know.
        inline = _ruled(skill, skill.modes() - {ExtractMode.AGENTIC} or skill.modes())
        return ModeChoice(_mode(inline), "rule", f"{why}, but the skill has no bulk mode")
    mode = _ruled(skill, allowed)
    if proposed is None:
        declared = skill.front_matter.extract_mode
        if mode is declared:
            return ModeChoice(_mode(mode), "declared", None)
        if why is None and declared is not None:
            why = f"the skill declares {_mode(declared)}, which it cannot run"
        return ModeChoice(_mode(mode), "rule", why)
    if ExtractMode(proposed) not in skill.modes():
        return ModeChoice(_mode(mode), "rule", f"the skill does not support {proposed}")
    return ModeChoice(_mode(mode), "rule", f"{why}: {proposed} is not allowed")


# A count is a number, or the length of a list, at the probe's path.
def probe_count(volume: SkillVolume, data: JsonValue) -> int | None:
    found = resolve(data, path_ref(volume.probe.count).parts)
    if isinstance(found, list):
        return len(found)
    return _count(found)


def _count(value: JsonValue) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


# A probe answer too large to return inline comes back as an artifact handle (ADR-018). Its
# count is the probe's when the items it moved are the list the probe counts.
def artifact_count(volume: SkillVolume, handle: JsonValue) -> int | None:
    if not isinstance(handle, dict):
        return None
    counted = "/".join(path_ref(volume.probe.count).parts)
    if handle.get("item_schema") != f"{volume.probe.tool}#/output/{counted}":
        return None
    return _count(handle.get("count"))
