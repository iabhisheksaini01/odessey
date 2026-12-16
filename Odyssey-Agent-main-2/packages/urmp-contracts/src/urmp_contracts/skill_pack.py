import hashlib
import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from urmp_contracts.base import ContractModel
from urmp_contracts.digest import sha256_hex
from urmp_contracts.envelopes import Role
from urmp_contracts.errors import ConfigError
from urmp_contracts.ids import Slug
from urmp_contracts.prompts import AgentPrompt, load_prompts
from urmp_contracts.skills import ExtractorCall, Skill, load_skill

# The skill pack as one versioned unit (doc 10, 3.3; ADR-026): what is in it, its hash, and what
# the Org Supervisor is told exists. Everything here is read from the pack folder. Prompts are
# keyed by version (ADR-032).
PACK_NAME = "urmp-skills"
VERSION_FILE = "VERSION"
SKILL_FOLDERS = "providers/*/*/*"
MAPPINGS_DIR = "mappings"
MAP_FILES = f"{MAPPINGS_DIR}/*/*.map.yaml"
SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


def _files(root: Path) -> list[tuple[str, Path]]:
    files: list[tuple[str, Path]] = []
    for path in root.rglob("*"):
        relative = path.relative_to(root).as_posix()
        # A link could pull content from outside the pack into its hash and its loaders.
        if path.is_symlink():
            raise ConfigError(f"skill pack: {relative} is a link; a pack holds only files")
        if path.is_file():
            files.append((relative, path))
    return sorted(files)


# sha256 over "<sha256 of file>  <path>\n" for every file in path order: the same value as
# `find . -type f | sed 's|^\./||' | LC_ALL=C sort | xargs shasum -a 256 | shasum -a 256`.
def pack_hash(root: Path) -> str:
    listing = hashlib.sha256()
    for relative, path in _files(root):
        listing.update(f"{sha256_hex(path.read_bytes())}  {relative}\n".encode())
    return f"sha256:{listing.hexdigest()}"


@dataclass(frozen=True, slots=True)
class SkillPack:
    root: Path
    version: str
    digest: str
    skills: Mapping[str, Skill]
    map_files: tuple[Path, ...]
    prompts: Mapping[str, AgentPrompt]

    @property
    def ref(self) -> str:
        return f"{PACK_NAME}@{self.version}"


def read_pack_version(root: Path) -> str:
    path = root / VERSION_FILE
    if not path.is_file():
        raise ConfigError(f"skill pack {root}: {VERSION_FILE} not found")
    version = path.read_text(encoding="utf-8").strip()
    if not SEMVER.match(version):
        raise ConfigError(f"skill pack {root}: {VERSION_FILE} must hold a semver version")
    return version


def load_skill_pack(root: Path) -> SkillPack:
    if not root.is_dir():
        raise ConfigError(f"skill pack {root} is not a folder")
    version = read_pack_version(root)
    digest = pack_hash(root)
    problems: list[str] = []
    skills: dict[str, Skill] = {}
    for folder in sorted(p for p in root.glob(SKILL_FOLDERS) if p.is_dir()):
        try:
            skill = load_skill(root, folder)
        except ConfigError as error:
            problems.append(str(error))
            continue
        skills[skill.ref] = skill
    prompts: Mapping[str, AgentPrompt] = {}
    try:
        prompts = load_prompts(root, version)
    except ConfigError as error:
        problems.append(str(error))
    if problems:
        raise ConfigError(f"skill pack {root} is invalid: {'; '.join(problems)}")
    return SkillPack(
        root=root,
        version=version,
        digest=digest,
        skills=MappingProxyType(skills),
        map_files=tuple(sorted(root.glob(MAP_FILES))),
        prompts=prompts,
    )


# What the gateway registry says about one tool, as the pack checks need it. Arguments are named
# as callers send them (aliases).
@dataclass(frozen=True, slots=True)
class ToolInfo:
    name: str
    role: Role
    arguments: frozenset[str]


GRANT_LISTS = (("read", Role.READ), ("execute", Role.EXECUTE), ("bulk", Role.BULK))
BULK_ROWS = "$.items"


def _grant_problems(skill: Skill, tools: Mapping[str, ToolInfo]) -> list[str]:
    if skill.tools is None:
        return []
    problems: list[str] = []
    for listed, role in GRANT_LISTS:
        for grant in getattr(skill.tools, listed):
            info = tools.get(grant.name)
            if info is None:
                problems.append(f"{grant.name} is not a gateway tool")
            elif info.role is not role:
                problems.append(f"{grant.name} has role {info.role}, listed under {listed}")
            elif unknown := sorted(set(grant.constraints) - info.arguments):
                problems.append(
                    f"{grant.name} limits arguments it does not take: {', '.join(unknown)}"
                )
    return problems


# The tool of each planned operation is one the skill grants for execution (ADR-059), as a write
# or as a bulk job (ADR-070).
def _operation_tool_problems(skill: Skill) -> list[str]:
    ops = skill.front_matter.operations
    if ops is None:
        return []
    tools = skill.tools
    granted = {g.name for g in (*tools.execute, *tools.bulk)} if tools else set()
    return [f"operation {kind} runs {name}, which tools.yaml does not grant for execution"
            for kind, name in sorted(ops.tools.items()) if name not in granted]  # fmt: skip


def _case_problems(skill: Skill, tools: Mapping[str, ToolInfo]) -> list[str]:
    problems: list[str] = []
    for number, case in enumerate(skill.fixtures, start=1):
        info = tools.get(case.tool)
        if info is not None and (unknown := sorted(set(case.args) - info.arguments)):
            problems.append(
                f"fixture case {number} passes arguments {case.tool} does not take: "
                f"{', '.join(unknown)}"
            )
    return problems


def _extractor_problems(skill: Skill, tools: Mapping[str, ToolInfo]) -> list[str]:
    if skill.extractor is None:
        return []
    problems: list[str] = []
    for call in skill.extractor.calls:
        info = tools.get(call.tool)
        if info is not None and (unknown := sorted(set(call.args) - info.arguments)):
            problems.append(
                f"extractor call {call.id} passes arguments {call.tool} does not take: "
                f"{', '.join(unknown)}"
            )
        if call.bulk is not None:
            problems += _bulk_problems(skill, call, call.bulk, tools)
    volume = skill.front_matter.volume
    if volume is not None:
        probe = tools.get(volume.probe.tool)
        if probe is None or probe.role is not Role.READ:
            problems.append(f"volume probe {volume.probe.tool} is not a gateway read tool")
        elif unknown := sorted(set(volume.probe.args) - probe.arguments):
            problems.append(
                f"volume probe passes arguments {volume.probe.tool} does not take: "
                f"{', '.join(unknown)}"
            )
    return problems


# The bulk tool takes the call's arguments, has the bulk role, and the skill lists it. Its job
# stores the source's items, so the call reads its rows from there too.
def _bulk_problems(
    skill: Skill, call: ExtractorCall, bulk: str, tools: Mapping[str, ToolInfo]
) -> list[str]:
    call_id = call.id
    info = tools.get(bulk)
    if info is None or info.role is not Role.BULK:
        return [f"extractor call {call_id} names {bulk}, which is not a gateway bulk tool"]
    problems = []
    if call.rows != BULK_ROWS:
        problems.append(f"extractor call {call_id} names {bulk}, so its rows must be {BULK_ROWS}")
    if unknown := sorted(set(call.args) - info.arguments):
        problems.append(
            f"extractor call {call_id} passes arguments {bulk} does not take: {', '.join(unknown)}"
        )
    listed = {grant.name for grant in skill.tools.bulk} if skill.tools else set()
    if bulk not in listed:
        problems.append(f"extractor call {call_id} names {bulk}, which tools.yaml does not list")
    return problems


# The skill checks of doc 10, 3.3 that need the gateway registry: granted tools exist with the
# role of the list they are in, limits and fixture arguments name real arguments, and every
# parent is a skill of the same provider. Mapping checks are in urmp_control.engines.mapping.
def check_skills(pack: SkillPack, tools: Mapping[str, ToolInfo]) -> list[str]:
    entities = {(s.front_matter.provider, s.front_matter.entity) for s in pack.skills.values()}
    problems: list[str] = []
    for ref, skill in pack.skills.items():
        front = skill.front_matter
        found = [
            *_grant_problems(skill, tools),
            *_operation_tool_problems(skill),
            *_case_problems(skill, tools),
            *_extractor_problems(skill, tools),
        ]
        if front.parent is not None and (front.provider, front.parent) not in entities:
            found.append(f"parent {front.parent} is not in the pack")
        problems += [f"{ref}: {problem}" for problem in found]
    return problems


class SkillsIndex(ContractModel):
    pack: str
    pack_hash: str
    source_provider: Slug
    target_provider: Slug
    source: dict[str, tuple[str, ...]]
    target: dict[str, tuple[str, ...]]


def _by_domain(skills: list[Skill]) -> dict[str, tuple[str, ...]]:
    tree: dict[str, list[str]] = defaultdict(list)
    for skill in skills:
        tree[skill.front_matter.domain.value].append(skill.front_matter.name)
    return {domain: tuple(sorted(names)) for domain, names in sorted(tree.items())}


# Lists what the pack holds for this run's providers: source skills (they extract) and target
# skills (they reconcile), each by domain. Nothing is listed that the pack does not hold.
def build_skills_index(
    pack: SkillPack, *, source_provider: str, target_provider: str
) -> SkillsIndex:
    skills = list(pack.skills.values())
    return SkillsIndex(
        pack=pack.ref,
        pack_hash=pack.digest,
        source_provider=source_provider,
        target_provider=target_provider,
        source=_by_domain(
            [
                s
                for s in skills
                if s.front_matter.provider == source_provider
                and s.front_matter.extract_mode is not None
            ]
        ),
        target=_by_domain(
            [
                s
                for s in skills
                if s.front_matter.provider == target_provider
                and s.front_matter.similarity is not None
            ]
        ),
    )
