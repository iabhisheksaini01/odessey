import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any, Self

from pydantic import Field

from urmp_contracts.api_coverage import ApiCoverage, ApiSnapshot
from urmp_contracts.base import ContractModel
from urmp_contracts.canonical.catalog import CANONICAL_TYPES, entity_name
from urmp_contracts.domains import OrgProposal
from urmp_contracts.envelopes import (
    ArtifactHandle,
    ArtifactRef,
    CallerContext,
    ToolCall,
    ToolError,
    UntrustedText,
    WouldResult,
)
from urmp_contracts.errors import ConfigError, SchemaIncompatibleError
from urmp_contracts.execution import ExecOperation
from urmp_contracts.ids import NonEmpty
from urmp_contracts.modes import ModeProposal
from urmp_contracts.plan_review import PlanReview
from urmp_contracts.rule_scenarios import RuleScenario, ScenarioDraft
from urmp_contracts.rules import RuleVersion
from urmp_contracts.settings import Settings
from urmp_contracts.target_snapshot import TargetReadPlan
from urmp_contracts.topology import TopologyProposal

ID_PREFIX = "urn:urmp:schema:"
DIALECT = "https://json-schema.org/draft/2020-12/schema"
VERSION_KEY = "x-urmp-schema-version"
SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
SemVer = Annotated[str, Field(pattern=SEMVER.pattern)]


@dataclass(frozen=True, order=True, slots=True)
class Version:
    major: int
    minor: int
    patch: int

    @classmethod
    def parse(cls, value: object) -> Self | None:
        match = SEMVER.match(value) if isinstance(value, str) else None
        return cls(*(int(part) for part in match.groups())) if match else None


@dataclass(frozen=True, slots=True)
class SchemaEntry:
    name: str
    model: type[ContractModel]

    @property
    def schema_id(self) -> str:
        return f"{ID_PREFIX}{self.name}"

    @property
    def version(self) -> str:
        return self.model.schema_version

    def generate(self) -> dict[str, Any]:
        return {
            "$schema": DIALECT,
            "$id": self.schema_id,
            VERSION_KEY: self.version,
            **self.model.model_json_schema(mode="validation"),
        }


def build_registry(
    entries: Iterable[tuple[str, type[ContractModel]]],
) -> Mapping[str, SchemaEntry]:
    registry: dict[str, SchemaEntry] = {}
    for name, model in entries:
        if name in registry:
            raise ConfigError(f"schema name {name!r} is registered twice")
        if Version.parse(getattr(model, "schema_version", None)) is None:
            raise ConfigError(f"{model.__name__} has no semver schema_version")
        registry[name] = SchemaEntry(name, model)
    return MappingProxyType(registry)


# Generic envelopes (ToolResult, AgentOutput) are exported per tool once tools exist (Phase 2).
SCHEMAS = build_registry(
    [
        *((f"canonical.{entity_name(model)}", model) for model in CANONICAL_TYPES),
        ("envelope.artifact_handle", ArtifactHandle),
        ("envelope.artifact_ref", ArtifactRef),
        ("envelope.caller_context", CallerContext),
        ("envelope.tool_call", ToolCall),
        ("envelope.tool_error", ToolError),
        ("envelope.untrusted_text", UntrustedText),
        ("envelope.would_result", WouldResult),
        ("settings.profile", Settings),
        ("skill.api_coverage", ApiCoverage),
        ("skill.api_snapshot", ApiSnapshot),
        ("discovery.mode_proposal", ModeProposal),
        ("discovery.org_proposal", OrgProposal),
        ("topology.proposal", TopologyProposal),
        ("target.read_plan", TargetReadPlan),
        ("plan.review", PlanReview),
        ("rule.version", RuleVersion),
        ("rule.scenario", RuleScenario),
        ("rule.scenario_draft", ScenarioDraft),
        ("execution.operation", ExecOperation),
    ]
)


class SchemaRef(ContractModel):
    id: NonEmpty = Field(alias="$id")
    version: SemVer


# A skill written for schema 1.4 works on runtime 1.6 but not on 1.3 (fields it uses may be
# missing) and not on 2.x (ADR-010).
def check_schema_ref(ref: SchemaRef, registry: Mapping[str, SchemaEntry] = SCHEMAS) -> SchemaEntry:
    entry = registry.get(ref.id.removeprefix(ID_PREFIX)) if ref.id.startswith(ID_PREFIX) else None
    if entry is None:
        raise SchemaIncompatibleError(f"unknown schema {ref.id}")
    wanted, runtime = Version.parse(ref.version), Version.parse(entry.version)
    if wanted is None or runtime is None:
        raise SchemaIncompatibleError(f"{ref.id}: version is not semver")
    if wanted.major != runtime.major:
        raise SchemaIncompatibleError(
            f"{ref.id}: skill needs major {wanted.major}, runtime has major {runtime.major}"
        )
    if wanted > runtime:
        raise SchemaIncompatibleError(
            f"{ref.id}: skill needs {ref.version}, newer than the runtime's {entry.version}"
        )
    return entry


_GROWABLE_MAPS = frozenset({"properties", "$defs"})
# Annotations: they describe values but never change which documents a schema accepts.
_ANNOTATIONS = frozenset({"default", "title", "description", "examples"})


def _without_annotations(value: dict[str, object]) -> dict[str, object]:
    return {k: v for k, v in value.items() if k not in _ANNOTATIONS}


# True when every document the old schema accepts, the new one accepts too, judged on structure.
# It is deliberately strict: anything it cannot prove additive counts as breaking.
def _accepts_superset(old: object, new: object, key: str | None = None) -> bool:
    if isinstance(old, dict) and isinstance(new, dict):
        # In properties and $defs the keys are names, so a property called "default" stays.
        if key not in _GROWABLE_MAPS:
            old, new = _without_annotations(old), _without_annotations(new)
        if not old.keys() <= new.keys():
            return False
        growable = key in _GROWABLE_MAPS
        if not growable and new.keys() != old.keys():
            return False
        return all(_accepts_superset(old[k], new[k], None if growable else k) for k in old)
    if key == "enum" and isinstance(old, list) and isinstance(new, list):
        return all(value in new for value in old)
    if key == "required" and isinstance(old, list) and isinstance(new, list):
        return all(value in old for value in new)
    return old == new


def _body(schema: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in schema.items() if k != VERSION_KEY}


def change_problem(old: Mapping[str, Any] | None, new: Mapping[str, Any]) -> str | None:
    if old is None:
        return None
    old_version, new_version = Version.parse(old.get(VERSION_KEY)), Version.parse(new[VERSION_KEY])
    if old_version is None or new_version is None:
        return "committed schema has no valid schema_version"
    if new_version < old_version:
        return "schema_version went down"
    if _body(old) == _body(new):
        return None
    if new_version == old_version:
        return "schema changed; bump schema_version"
    if new_version.major == old_version.major and not _accepts_superset(_body(old), _body(new)):
        return "breaking change; bump the major schema_version"
    return None


def render_schema(schema: Mapping[str, Any]) -> str:
    return json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _committed(text: str | None) -> dict[str, Any] | None:
    if text is None:
        return None
    try:
        loaded = json.loads(text)
    except json.JSONDecodeError:
        return None
    return loaded if isinstance(loaded, dict) else None


def export_schemas(
    out_dir: Path,
    registry: Mapping[str, SchemaEntry] = SCHEMAS,
    *,
    check: bool = False,
) -> list[str]:
    problems: list[str] = []
    for name, entry in registry.items():
        path = out_dir / f"{name}.json"
        new = entry.generate()
        text = render_schema(new)
        current = path.read_text(encoding="utf-8") if path.is_file() else None
        if current == text:
            continue
        problem = change_problem(_committed(current), new)
        if problem:
            problems.append(f"{name}: {problem}")
        elif check:
            problems.append(f"{name}: missing or out of date; run urmp-contracts export-schemas")
        else:
            out_dir.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
    expected = {f"{name}.json" for name in registry}
    if out_dir.is_dir():
        problems += [
            f"{path.name}: no model exports it; removing a schema is a breaking change, "
            "delete the file by hand"
            for path in sorted(out_dir.glob("*.json"))
            if path.name not in expected
        ]
    return problems
