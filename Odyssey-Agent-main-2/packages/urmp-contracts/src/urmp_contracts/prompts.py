import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Self

from pydantic import Field, RootModel, ValidationError, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.digest import sha256_digest
from urmp_contracts.envelopes import ChatAlias
from urmp_contracts.errors import ConfigError, describe_validation_error
from urmp_contracts.ids import AgentName, NonEmpty, PromptVersion, Sha256Digest
from urmp_contracts.skills import SemVer, split_front_matter, validated

# Agent prompt templates in the skill pack (doc 10, 4.4; ADR-032): prompts/{agent}/v{n}.md.
# prompts/lock.json pins each version's file digest to the pack version it was locked in. Once
# VERSION moves past that pack version the prompt is released: its text cannot change and its
# file cannot go, so a recorded prompt_version always names one text.
PROMPTS_DIR = "prompts"
LOCK_FILE = f"{PROMPTS_DIR}/lock.json"
PROMPT_FILE = re.compile(r"^v([1-9]\d*)\.md$")
# The output contract of the skill the agent works on (ADR-027); otherwise a contract name.
SKILL_OUTPUT = "skill"
OutputSchema = Annotated[str, Field(pattern=rf"^(?:{SKILL_OUTPUT}|[A-Z][A-Za-z0-9]*)$")]
LOCK_HINT = "run urmp-contracts lock-prompts"


class PromptFrontMatter(ContractModel):
    agent: AgentName
    version: PromptVersion
    model_aliases: Annotated[tuple[ChatAlias, ...], Field(min_length=1)]
    output_schema: OutputSchema
    changelog: Annotated[tuple[NonEmpty, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.version.partition("@")[0] != self.agent:
            raise ValueError(f"version must be a version of {self.agent}")
        if len(set(self.model_aliases)) != len(self.model_aliases):
            raise ValueError("model_aliases must not repeat an alias")
        return self


@dataclass(frozen=True, slots=True)
class AgentPrompt:
    front_matter: PromptFrontMatter
    text: str
    digest: str

    @property
    def agent(self) -> str:
        return self.front_matter.agent

    @property
    def version(self) -> str:
        return self.front_matter.version

    # Versions in the pack are whole numbers, from the file name.
    @property
    def number(self) -> int:
        return int(self.version.rpartition("@")[2])


class LockEntry(ContractModel):
    pack: SemVer
    sha256: Sha256Digest


class PromptLock(RootModel[dict[PromptVersion, LockEntry]]):
    pass


def parse_prompt(data: bytes, where: str) -> AgentPrompt:
    meta, body = split_front_matter(data.decode("utf-8"), where)
    front = validated(PromptFrontMatter, meta, where)
    if not body.strip():
        raise ConfigError(f"{where}: no prompt text after the front matter")
    return AgentPrompt(front, body, sha256_digest(data))


def _load(root: Path, path: Path) -> AgentPrompt:
    where = path.relative_to(root).as_posix()
    parts = Path(where).parts
    found = PROMPT_FILE.match(parts[-1]) if len(parts) == 3 else None
    if found is None:
        raise ConfigError(f"{where}: a prompt belongs in {PROMPTS_DIR}/{{agent}}/v{{n}}.md")
    prompt = parse_prompt(path.read_bytes(), where)
    if prompt.agent != parts[1]:
        raise ConfigError(f"{where}: agent must be the folder name {parts[1]}")
    if prompt.version != f"{parts[1]}@{found.group(1)}":
        raise ConfigError(
            f"{where}: version must be {parts[1]}@{found.group(1)}, as the file name says"
        )
    return prompt


def _read(root: Path) -> tuple[dict[str, AgentPrompt], list[str]]:
    folder = root / PROMPTS_DIR
    prompts: dict[str, AgentPrompt] = {}
    problems: list[str] = []
    if not folder.is_dir():
        return prompts, problems
    for path in sorted(p for p in folder.rglob("*") if p.is_file() and p != root / LOCK_FILE):
        try:
            prompt = _load(root, path)
        except ConfigError as error:
            problems.append(str(error))
            continue
        prompts[prompt.version] = prompt
    return prompts, problems


def _read_lock(root: Path) -> dict[str, LockEntry]:
    path = root / LOCK_FILE
    if not path.is_file():
        return {}
    try:
        return PromptLock.model_validate_json(path.read_bytes()).root
    except ValidationError as error:
        raise ConfigError(f"{LOCK_FILE}: {describe_validation_error(error)}") from None


def _semver(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _released(entry: LockEntry, pack_version: str) -> bool:
    return _semver(entry.pack) < _semver(pack_version)


def _changed(version: str, entry: LockEntry, pack_version: str) -> str:
    if _released(entry, pack_version):
        return f"{version} was released in pack {entry.pack} and cannot change; add a new version"
    return f"{version} changed since it was locked; {LOCK_HINT}"


def _removed(version: str, entry: LockEntry, pack_version: str) -> str:
    if _released(entry, pack_version):
        return f"{version} was released in pack {entry.pack}; its file must stay"
    return f"{version} is locked but has no file; {LOCK_HINT}"


def _lock_problems(
    prompts: Mapping[str, AgentPrompt], lock: Mapping[str, LockEntry], pack_version: str
) -> list[str]:
    problems: list[str] = []
    for version, prompt in prompts.items():
        entry = lock.get(version)
        if entry is None:
            problems.append(f"{version} is not in {LOCK_FILE}; {LOCK_HINT}")
        elif entry.sha256 != prompt.digest:
            problems.append(_changed(version, entry, pack_version))
    for version, entry in sorted(lock.items()):
        if _semver(entry.pack) > _semver(pack_version):
            problems.append(
                f"{version} is locked in pack {entry.pack}, after VERSION {pack_version}"
            )
        elif version not in prompts:
            problems.append(_removed(version, entry, pack_version))
    return problems


def load_prompts(root: Path, pack_version: str) -> Mapping[str, AgentPrompt]:
    prompts, problems = _read(root)
    if not problems:
        problems = _lock_problems(prompts, _read_lock(root), pack_version)
    if problems:
        raise ConfigError("; ".join(problems))
    return MappingProxyType(prompts)


# Locks new versions, and versions changed or removed while the pack version they were locked in
# is still VERSION. Refuses, and writes nothing, when a released version changed or went.
def lock_prompts(root: Path, pack_version: str) -> list[str]:
    prompts, problems = _read(root)
    if problems:
        return problems
    lock = _read_lock(root)
    updated = dict(lock)
    for version, prompt in prompts.items():
        entry = lock.get(version)
        if entry is not None and entry.sha256 == prompt.digest:
            continue
        if entry is not None and _released(entry, pack_version):
            problems.append(_changed(version, entry, pack_version))
            continue
        updated[version] = LockEntry(pack=pack_version, sha256=prompt.digest)
    for version, entry in lock.items():
        if version in prompts:
            continue
        if _released(entry, pack_version):
            problems.append(_removed(version, entry, pack_version))
        else:
            del updated[version]
    if problems or updated == lock:
        return problems
    text = json.dumps(
        {version: updated[version].model_dump() for version in sorted(updated)}, indent=2
    )
    (root / LOCK_FILE).write_text(f"{text}\n", encoding="utf-8")
    return []
