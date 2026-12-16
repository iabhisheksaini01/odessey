import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal, Self

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    JsonValue,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    model_validator,
)

from urmp_contracts.base import ContractModel
from urmp_contracts.canonical.catalog import CATALOG
from urmp_contracts.canonical.entity import Domain, sorted_unique
from urmp_contracts.checklist import ChecklistQuestion
from urmp_contracts.errors import ConfigError, describe_validation_error
from urmp_contracts.ids import NonEmpty, Slug, ToolName
from urmp_contracts.tool_errors import ToolErrorCode
from urmp_contracts.unknowns import UnknownRule

# The skill folder contract (doc 10, 3.1; ADR-024):
#   skills/providers/{provider}/{domain}/{name}/SKILL.md, schema.json, tools.yaml, fixtures/, evals/
SKILL_FILE = "SKILL.md"
FIXTURES_DIR = "fixtures"
FIXTURE_CASES = "cases.yaml"
EVALS_DIR = "evals"
EVALS_FILE = "evals.yaml"
JSON_SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"
SOURCE_SECTIONS = ("What exists", "How to extract", "Gotchas", "Output contract")

EntityName = Annotated[str, Field(pattern=r"^[a-z][a-z-]*\.[a-z][a-z0-9-]*$")]
SemVer = Annotated[str, Field(pattern=r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")]
FileName = Annotated[str, Field(pattern=r"^[a-z0-9_-]+\.(json|yaml)$")]
# A file directly inside fixtures/: no folders, so a case cannot name a file outside it.
FixtureFile = Annotated[str, Field(pattern=r"^[a-z0-9_-]+(\.[a-z0-9_-]+)*\.json$")]
Scalar = StrictStr | StrictInt | StrictBool
LocalName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
DslPath = Annotated[str, Field(pattern=r"^\$(?:\.[A-Za-z_][A-Za-z0-9_]*)+$")]
# An extractor call's rows may be the whole response: a read of one object is one row.
RowsPath = Annotated[str, Field(pattern=r"^\$(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")]
# A source map in the pack, relative to mappings/.
MapPath = Annotated[str, Field(pattern=r"^[a-z0-9-]+__canonical/[a-z0-9_-]+\.map\.yaml$")]


class ExtractMode(StrEnum):
    AGENTIC = "agentic"
    DETERMINISTIC = "deterministic"
    BULK = "bulk"


# A path into the target object, as the reconciler reads it (Phase 9).
class NormalizeStep(ContractModel):
    sort: str | None = None
    default: dict[str, JsonValue] | None = None

    @model_validator(mode="after")
    def _one_action(self) -> Self:
        if (self.sort is None) == (self.default is None):
            raise ValueError("a normalize step has exactly one of sort or default")
        return self


# Doc 10, 9.2 (ADR-056): a difference that still counts as the same object. superset: the
# found list holds every desired value; extra_keys: the found mapping holds every desired key and
# value; case_insensitive: the strings differ only in case.
class EquivalenceRule(ContractModel):
    kind: Literal["superset", "extra_keys", "case_insensitive"]
    path: NonEmpty


# A found object the platform made: the value at path starts with prefix, or equals equals.
class ManagedMarker(ContractModel):
    path: NonEmpty
    prefix: NonEmpty | None = None
    equals: Scalar | None = None

    @model_validator(mode="after")
    def _one_test(self) -> Self:
        if (self.prefix is None) == (self.equals is None):
            raise ValueError("a managed marker has exactly one of prefix or equals")
        return self


# One way a human may settle a conflict with an object that already exists (doc 10, 9.2;
# ADR-056). An option that destroys what exists needs a reason and is never the default.
# What an answer does to the plan (doc 10, 10.1; ADR-057): create ours as desired, create it
# under the skill's renamed name, replace the existing (delete, then create), update the existing
# to ours, reuse the existing as it is, or nothing.
Effect = Literal["create", "create_renamed", "replace", "update_existing", "reuse", "none"]


class ConflictOption(ContractModel):
    key: Annotated[str, Field(pattern=r"^[a-z][a-z_]*$")]
    text: Annotated[str, Field(min_length=1, max_length=200)]
    effect: Effect
    default: bool = False
    needs_reason: bool = False


Level = Annotated[int, Field(ge=0, le=11)]


OpKind = Annotated[str, Field(pattern=r"^[a-z][a-z_]*$")]


# A later operation on the same object, at its own level; when names a field the desired object
# must hold something in for the operation to exist, unless one it must not (ADR-070). before
# runs it ahead of the object's own operation instead; after names follow-ups it waits for.
class FollowOperation(ContractModel):
    kind: OpKind
    level: Level
    when: NonEmpty | None = None
    unless: NonEmpty | None = None
    before: bool = False
    after: tuple[OpKind, ...] = ()


# The object's create runs as another kind when the desired object holds something in when, such
# as a placeholder repository for a source that cannot be imported (ADR-070).
class CreateVariant(ContractModel):
    when: NonEmpty
    kind: OpKind


# A choice a human makes about a desired object before it is planned (doc 10, 12.3; ADR-070):
# asked when the object holds something in when and the target does not hold it yet; the answer
# sets fields on the desired object, which the variants and follow-ups read.
class SourceOption(ContractModel):
    key: OpKind
    text: Annotated[str, Field(min_length=1, max_length=200)]
    sets: dict[NonEmpty, JsonValue] = Field(default_factory=dict)
    default: bool = False
    needs_reason: bool = False


class SourceOptions(ContractModel):
    when: NonEmpty
    question: Annotated[str, Field(min_length=1, max_length=300)]
    options: Annotated[tuple[SourceOption, ...], Field(min_length=2)]

    @model_validator(mode="after")
    def _one_safe_default(self) -> Self:
        defaults = [o for o in self.options if o.default]
        if len(defaults) != 1:
            raise ValueError("source options need exactly one default")
        if defaults[0].needs_reason:
            raise ValueError("the default source option cannot need a reason")
        keys = [o.key for o in self.options]
        if len(set(keys)) != len(keys):
            raise ValueError("source option keys repeat")
        return self

    @property
    def default(self) -> SourceOption:
        return next(o for o in self.options if o.default)


# What a plan may do to an object itself (ADR-057, ADR-059).
OBJECT_KINDS = frozenset({"create", "update", "delete", "invite"})


# An object this one names, so its operation waits for that object's (doc 10, 10.1; ADR-057).
# path is a similarity path, where [*] reads every item of a list and a trailing .* the keys of a
# mapping; applies_to is the operation that needs it: "object" or a follow-up's kind.
class Reference(ContractModel):
    path: NonEmpty
    entity: EntityName
    type: Literal["reference", "containment"] = "reference"
    applies_to: Annotated[str, Field(pattern=r"^[a-z][a-z_]*$")] = "object"


class Rename(ContractModel):
    paths: Annotated[tuple[NonEmpty, ...], Field(min_length=1)]
    suffix: Annotated[str, Field(pattern=r"^-[a-z0-9-]+$")]


# The operations an object needs on the target (doc 10, 10.1; ADR-057): its own create, update
# or delete at level, then each follow-up.
class TargetOperations(ContractModel):
    level: Level
    follow: tuple[FollowOperation, ...] = ()
    variants: tuple[CreateVariant, ...] = ()
    rename: Rename | None = None
    references: tuple[Reference, ...] = ()
    # The execute tool of each operation kind (doc 10, 10.3; ADR-059): create, update, delete or
    # invite for the object, or a follow-up's kind. Each is one of the skill's execute grants.
    tools: dict[Annotated[str, Field(pattern=r"^[a-z][a-z_]*$")], ToolName] = Field(
        default_factory=dict
    )
    # The operation whose tool removes what a create made, should the run roll back before
    # cutover (doc 10, 12.1 and 12.4; ADR-067). None: a create here cannot be undone.
    compensation: Annotated[str, Field(pattern=r"^[a-z][a-z_]*$")] | None = None

    @model_validator(mode="after")
    def _follow_after(self) -> Self:
        early = [f.kind for f in self.follow if f.level < self.level]
        if early:
            raise ValueError(f"{', '.join(early)} would run before the object")
        kinds = {"object", *(f.kind for f in self.follow)}
        unknown = sorted({r.applies_to for r in self.references} - kinds)
        if unknown:
            raise ValueError(f"references apply to unknown operations: {', '.join(unknown)}")
        follows = {f.kind for f in self.follow}
        waits = sorted({k for f in self.follow for k in f.after} - follows)
        if waits:
            raise ValueError(f"follow-ups wait for unknown follow-ups: {', '.join(waits)}")
        late = [f.kind for f in self.follow if f.before and f.level != self.level]
        if late:
            raise ValueError(f"{', '.join(late)} runs before the object, so at its level")
        known = {*OBJECT_KINDS, *follows, *(v.kind for v in self.variants)}
        stray = sorted(set(self.tools) - known)
        if stray:
            raise ValueError(f"tools for unknown operations: {', '.join(stray)}")
        untooled = sorted({v.kind for v in self.variants} - set(self.tools))
        if untooled:
            raise ValueError(f"variants without a tool: {', '.join(untooled)}")
        if self.compensation is not None and self.compensation not in self.tools:
            raise ValueError(f"compensation {self.compensation} has no tool")
        return self

    def compensation_tool(self) -> str | None:
        return self.tools[self.compensation] if self.compensation else None

    # The kinds that create the object itself: create, an invitation sent, or a variant of a
    # create (ADR-070, ADR-078).
    @property
    def create_kinds(self) -> frozenset[str]:
        return frozenset({"create", "invite", *(v.kind for v in self.variants)})


class Similarity(ContractModel):
    identity_key: Annotated[tuple[str, ...], Field(min_length=1)]
    ignore_fields: tuple[str, ...] = ()
    normalize: tuple[NormalizeStep, ...] = ()
    # The human-readable form of equivalent; the classifier reads only equivalent.
    equivalent_when: tuple[str, ...] = ()
    equivalent: tuple[EquivalenceRule, ...] = ()
    managed_marker: str | None = None
    managed: ManagedMarker | None = None


# How a record's entity id is formed from one provider object as the tools return it: both are
# mapping DSL expressions over that object (ADR-031). The extractor and the agent use the same.
class RecordIds(ContractModel):
    scope: NonEmpty
    source_id: NonEmpty


# How much a skill extracts in one scope, and the limits of each mode (doc 10, 7.1; ADR-044).
# The probe is a read call made with the scope, like an extractor call; count is a path to a
# number, or to a list whose length is the count. Up to agentic_max any supported mode may run;
# past it the agent does not; past inline_max only bulk does.
class VolumeProbe(ContractModel):
    tool: ToolName
    args: dict[str, JsonValue] = Field(default_factory=dict)
    count: DslPath


class SkillVolume(ContractModel):
    probe: VolumeProbe
    agentic_max: Annotated[int, Field(ge=0)]
    inline_max: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.agentic_max > self.inline_max:
            raise ValueError("agentic_max cannot be above inline_max")
        return self


class SkillFrontMatter(ContractModel):
    entity: EntityName
    provider: Slug
    domain: Domain
    parent: EntityName | None = None
    version: SemVer
    extract_mode: ExtractMode | None = None
    volume_hint: str | None = None
    volume: SkillVolume | None = None
    unreadable_policy: Literal["checklist"] | None = None
    similarity: Similarity | None = None
    # Catalog entity whose records the skill outputs; schema.json is then generated (ADR-024).
    canonical: str | None = None
    schema_file: FileName | None = Field(default=None, alias="schema")
    tools: FileName | None = None
    extractor: FileName | None = None
    ids: RecordIds | None = None
    # What a human answers for this entity (doc 10, 7.4; ADR-049).
    checklist: tuple[ChecklistQuestion, ...] = ()
    # What makes one of its records unknown, for the Unknown Investigator (ADR-050).
    unknowns: tuple[UnknownRule, ...] = ()
    # A target skill: the canonical types it lowers, so the snapshot reads it when the run has
    # records of one (doc 10, 9.1; ADR-055).
    carries: Annotated[tuple[str, ...], AfterValidator(sorted_unique)] = ()
    conflict_options: tuple[ConflictOption, ...] = ()
    # A choice about the desired object before it is planned (ADR-070).
    source_options: SourceOptions | None = None
    operations: TargetOperations | None = None
    # A target skill: parameters the provider's API requires of a rule type, each with the value
    # that requires nothing; a lowering that leaves one out sends that value (ADR-066).
    rule_parameters: dict[NonEmpty, dict[NonEmpty, JsonValue]] = Field(default_factory=dict)
    # A target skill: each source event and the target events that carry it; a source event not
    # listed has no target event (ADR-076).
    event_map: dict[NonEmpty, tuple[NonEmpty, ...]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if not self.entity.startswith(f"{self.domain}."):
            raise ValueError(f"entity must start with its domain, {self.domain}.")
        if self.extract_mode is None and self.similarity is None and not self.checklist:
            raise ValueError("a skill needs extract_mode or similarity (or both), or questions")
        if self.extract_mode is not None and self.unreadable_policy is None:
            raise ValueError("a skill with extract_mode needs unreadable_policy")
        if self.canonical is not None:
            if self.canonical not in CATALOG:
                raise ValueError(f"canonical {self.canonical!r} is not a catalog entity")
            if self.schema_file is None:
                raise ValueError("a skill with canonical needs a schema file")
        # Deterministic means an extractor declared in the skill, with no model (doc 10, 7.1).
        if self.extract_mode is ExtractMode.DETERMINISTIC and self.extractor is None:
            raise ValueError("a deterministic skill needs an extractor")
        if self.extractor is not None and (self.canonical is None or self.tools is None):
            raise ValueError("a skill with an extractor needs canonical and tools")
        if self.extract_mode is not None and self.canonical is not None and self.ids is None:
            raise ValueError("a source skill with canonical records needs ids")
        if self.volume is not None and self.extractor is None:
            raise ValueError("a skill with volume needs an extractor, whose inputs scope the probe")
        self._check_questions()
        kinds = [rule.kind for rule in self.unknowns]
        if len(set(kinds)) != len(kinds):
            raise ValueError("unknown kinds must be distinct")
        if self.unknowns and self.canonical is None:
            raise ValueError("unknowns are found in canonical records; the skill has none")
        unknown = sorted(set(self.carries) - set(CATALOG))
        if unknown:
            raise ValueError(f"carries {', '.join(unknown)}: not a catalog entity")
        if self.carries and (self.similarity is None or self.extract_mode is not None):
            raise ValueError("only a target skill (similarity, no extract_mode) carries types")
        self._check_conflict_options()
        if self.operations is not None and (self.similarity is None or self.extract_mode):
            raise ValueError("only a target skill has operations")
        if self.rule_parameters and (self.similarity is None or self.extract_mode):
            raise ValueError("only a target skill has rule parameters")
        if self.event_map and (self.similarity is None or self.extract_mode):
            raise ValueError("only a target skill has an event map")
        return self

    # A skill of questions alone is for settings no API exposes: it reads nothing, so it can only
    # ask always. A source skill asks at most one question when its read is unreadable.
    def _check_questions(self) -> None:
        keys = [q.key for q in self.checklist]
        if len(set(keys)) != len(keys):
            raise ValueError("checklist question keys must be distinct")
        if self.asks_only():
            reads = (self.canonical, self.schema_file, self.tools, self.extractor, self.ids)
            if any(field is not None for field in reads):
                raise ValueError("a skill of checklist questions alone reads nothing")
            if self.unreadable_question() is not None:
                raise ValueError("a skill that reads nothing has no unreadable question")
        if sum(q.when == "unreadable" for q in self.checklist) > 1:
            raise ValueError("a skill asks at most one unreadable question")

    def _check_conflict_options(self) -> None:
        options = self.conflict_options
        if not options:
            return
        if self.similarity is None or self.extract_mode is not None:
            raise ValueError("only a target skill has conflict options")
        keys = [o.key for o in options]
        if len(set(keys)) != len(keys):
            raise ValueError("conflict option keys must be distinct")
        defaults = [o for o in options if o.default]
        if len(defaults) != 1:
            raise ValueError("conflict options need exactly one default")
        if defaults[0].needs_reason:
            raise ValueError("the default conflict option needs no reason")

    def default_conflict_option(self) -> str | None:
        return next((o.key for o in self.conflict_options if o.default), None)

    def asks_only(self) -> bool:
        return self.extract_mode is None and self.similarity is None

    def unreadable_question(self) -> ChecklistQuestion | None:
        return next((q for q in self.checklist if q.when == "unreadable"), None)

    @property
    def name(self) -> str:
        return self.entity.partition(".")[2]

    @property
    def ref(self) -> str:
        return f"{self.provider}/{self.entity}@{self.version}"


# Enforced by the gateway on every call by an agent holding the skill (ADR-024).
class ArgConstraint(ContractModel):
    enum: Annotated[tuple[Scalar, ...], Field(min_length=1)] | None = None
    pattern: str | None = None

    @model_validator(mode="after")
    def _valid(self) -> Self:
        if self.enum is None and self.pattern is None:
            raise ValueError("a constraint needs enum or pattern")
        if self.pattern is not None:
            if not (self.pattern.startswith("^") and self.pattern.endswith("$")):
                raise ValueError("pattern must be anchored with ^ and $")
            try:
                re.compile(self.pattern)
            except re.error as error:
                raise ValueError(f"pattern does not compile: {error}") from None
        return self

    def allows(self, value: JsonValue) -> bool:
        # bool is an int in Python; the type check keeps True from matching 1.
        if self.enum is not None and not any(
            type(allowed) is type(value) and allowed == value for allowed in self.enum
        ):
            return False
        if self.pattern is not None:
            return isinstance(value, str) and re.search(self.pattern, value) is not None
        return True


class ToolGrant(ContractModel):
    name: ToolName
    constraints: dict[str, ArgConstraint] = Field(default_factory=dict)


class SkillTools(ContractModel):
    read: tuple[ToolGrant, ...] = ()
    execute: tuple[ToolGrant, ...] = ()
    bulk: tuple[ToolGrant, ...] = ()

    @model_validator(mode="after")
    def _granted_once(self) -> Self:
        names = [grant.name for grant in (*self.read, *self.execute, *self.bulk)]
        repeated = sorted({name for name in names if names.count(name) > 1})
        if repeated:
            raise ValueError(f"tools granted more than once: {', '.join(repeated)}")
        return self

    # Agents hold read tools only (doc 10, 3.4), so this is what the gateway enforces for them.
    def read_grants(self) -> dict[str, dict[str, ArgConstraint]]:
        return {grant.name: dict(grant.constraints) for grant in self.read}


# One tool call replayed from recordings (doc 10, 3.3): the responses are served by their recorded
# request path, in order, and the tool must return the expected output or fail with the error.
class FixtureCase(ContractModel):
    tool: ToolName
    args: dict[str, JsonValue] = Field(default_factory=dict)
    responses: Annotated[tuple[FixtureFile, ...], Field(min_length=1)]
    output: FixtureFile | None = None
    error: ToolErrorCode | None = None

    @model_validator(mode="after")
    def _one_expectation(self) -> Self:
        if (self.output is None) == (self.error is None):
            raise ValueError("a case expects exactly one of output or error")
        return self

    @property
    def files(self) -> tuple[str, ...]:
        return (*self.responses, *([self.output] if self.output else []))


# A deterministic extractor as data (doc 10, 7.1; ADR-031): read tool calls through the gateway,
# lookup tables from their rows, then one source map over the rows of one call. Strings in args
# are mapping DSL expressions over the task scope.
# bulk names the job tool that reads the same rows at volume, in the bulk mode (ADR-044): it
# takes the call's arguments and its rows have the shape of the call's.
class ExtractorCall(ContractModel):
    id: LocalName
    tool: ToolName
    args: dict[str, JsonValue] = Field(default_factory=dict)
    rows: RowsPath
    bulk: ToolName | None = None


# Where a row names a principal: its kind (identity or group, the canonical entity) and the
# scope and source id that entity's own skill builds its id from (ADR-047).
class PrincipalRef(ContractModel):
    kind: DslPath
    scope: DslPath
    source_id: DslPath


class ExtractorTable(ContractModel):
    from_: LocalName = Field(alias="from")
    key: DslPath
    unique: bool = False
    # Rows become principal references {kind, id}, so a map can name another entity's record.
    principal: PrincipalRef | None = None

    @model_validator(mode="after")
    def _principal_rows_are_unique(self) -> Self:
        if self.principal is not None and not self.unique:
            raise ValueError("a principal table is keyed uniquely")
        return self


class ExtractorRecords(ContractModel):
    from_: LocalName = Field(alias="from")
    map: MapPath
    # Match predicates, as in a map rule's match: only the rows they select are this skill's
    # records, when two entities read one API (ADR-047).
    where: dict[str, JsonValue] = Field(default_factory=dict)


class SkillExtractor(ContractModel):
    # No inputs: an org-level entity, such as users, extracted once per run (ADR-046).
    inputs: tuple[LocalName, ...] = ()
    calls: Annotated[tuple[ExtractorCall, ...], Field(min_length=1)]
    tables: dict[LocalName, ExtractorTable] = Field(default_factory=dict)
    records: ExtractorRecords

    @model_validator(mode="after")
    def _references(self) -> Self:
        ids = [call.id for call in self.calls]
        repeated = sorted({call_id for call_id in ids if ids.count(call_id) > 1})
        if repeated:
            raise ValueError(f"call ids used more than once: {', '.join(repeated)}")
        named = {f"table {name}": table.from_ for name, table in self.tables.items()}
        for where, source in {**named, "records": self.records.from_}.items():
            if source not in ids:
                raise ValueError(f"{where} reads {source}, which is not a call")
        return self

    def call(self, call_id: str) -> ExtractorCall:
        return next(call for call in self.calls if call.id == call_id)


# The entity agent's eval set for this skill (doc 10, 4.6; ADR-034): each case is a task scope
# answered from the skill's recorded fixtures, and the output the agent must submit. The gate is
# part of the pack, so changing it is a reviewed pack change.
class EvalCase(ContractModel):
    id: Slug
    scope: dict[LocalName, NonEmpty]
    expected: FixtureFile


class SkillEvals(ContractModel):
    min_field_accuracy: Annotated[float, Field(ge=0, le=1)]
    cases: Annotated[tuple[EvalCase, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _unique(self) -> Self:
        ids = [case.id for case in self.cases]
        repeated = sorted({i for i in ids if ids.count(i) > 1})
        if repeated:
            raise ValueError(f"case {', '.join(repeated)} more than once")
        return self


class SkillOutput[T: BaseModel](ContractModel):
    records: tuple[T, ...]


def schema_id(front: SkillFrontMatter) -> str:
    return f"urmp:skills/{front.provider}/{front.entity}"


# What an agent working on the skill submits: records of the skill's catalog entity.
def skill_output_model(front: SkillFrontMatter) -> type[BaseModel]:
    if front.canonical is None:
        raise ConfigError(f"{front.ref} has no canonical type for its output")
    record: Any = CATALOG[front.canonical]
    model: type[BaseModel] = SkillOutput[record]
    return model


# submit_result takes an object, so the records sit under one key (doc 10, 3.4).
def skill_output_schema(front: SkillFrontMatter) -> dict[str, JsonValue]:
    schema: dict[str, JsonValue] = skill_output_model(front).model_json_schema()
    return {
        "$schema": JSON_SCHEMA_DIALECT,
        "$id": schema_id(front),
        "version": front.version,
        **schema,
    }


@dataclass(frozen=True, slots=True)
class Skill:
    folder: Path
    front_matter: SkillFrontMatter
    body: str
    tools: SkillTools | None
    schema: Mapping[str, JsonValue] = field(default_factory=dict)
    fixtures: tuple[FixtureCase, ...] = ()
    extractor: SkillExtractor | None = None
    evals: SkillEvals | None = None

    @property
    def ref(self) -> str:
        return self.front_matter.ref

    # The declared mode, and: deterministic with the extractor, agentic with the eval set that
    # gates the agent (ADR-034). Bulk only ever with an extractor call that names a bulk tool,
    # declared or not, since nothing else can run it.
    def modes(self) -> frozenset[ExtractMode]:
        declared = self.front_matter.extract_mode
        if declared is None:
            return frozenset()
        found = {declared} - {ExtractMode.BULK}
        if self.extractor is not None:
            found.add(ExtractMode.DETERMINISTIC)
            if any(call.bulk for call in self.extractor.calls):
                found.add(ExtractMode.BULK)
        if self.evals is not None:
            found.add(ExtractMode.AGENTIC)
        return frozenset(found)


def split_front_matter(text: str, where: str) -> tuple[dict[str, object], str]:
    if not text.startswith("---\n"):
        raise ConfigError(f"{where}: front matter must open the file with ---")
    head, fence, body = text[4:].partition("\n---\n")
    if not fence:
        raise ConfigError(f"{where}: front matter is not closed with ---")
    try:
        meta = yaml.safe_load(head)
    except yaml.YAMLError as error:
        raise ConfigError(f"{where}: front matter is not valid yaml ({error})") from None
    if not isinstance(meta, dict):
        raise ConfigError(f"{where}: front matter must be a mapping")
    return meta, body


def validated[M: BaseModel](model: type[M], data: object, where: str) -> M:
    try:
        return model.model_validate(data)
    except ValidationError as error:
        raise ConfigError(f"{where}: {describe_validation_error(error)}") from None


def _file(folder: Path, name: str, where: str) -> str:
    path = folder / name
    if not path.is_file():
        raise ConfigError(f"{where}: {name} is named in the front matter but does not exist")
    return path.read_text(encoding="utf-8")


def _schema(folder: Path, front: SkillFrontMatter, where: str) -> dict[str, JsonValue]:
    if front.schema_file is None:
        return {}
    name = front.schema_file
    try:
        schema = json.loads(_file(folder, name, where))
    except json.JSONDecodeError:
        raise ConfigError(f"{where}: {name} is not valid JSON") from None
    if front.canonical is not None:
        if schema != skill_output_schema(front):
            raise ConfigError(
                f"{where}: {name} is out of date; run urmp-contracts export-skill-schemas"
            )
        return dict(schema)
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise ConfigError(f"{where}: {name} must describe an object")
    if schema.get("$id") != schema_id(front):
        raise ConfigError(f"{where}: {name} $id must be {schema_id(front)}")
    if schema.get("version") != front.version:
        raise ConfigError(f"{where}: {name} version must be the skill version {front.version}")
    return schema


def _check_body(front: SkillFrontMatter, body: str, where: str) -> None:
    if front.extract_mode is None:
        return
    headings = set(re.findall(r"^## (.+?)\s*$", body, flags=re.MULTILINE))
    missing = [section for section in SOURCE_SECTIONS if section not in headings]
    if missing:
        raise ConfigError(f"{where}: SKILL.md is missing sections: {', '.join(missing)}")


def _granted(tools: SkillTools | None) -> set[str]:
    if tools is None:
        return set()
    return {grant.name for grant in (*tools.read, *tools.execute, *tools.bulk)}


def _fixture_cases(folder: Path, tools: SkillTools | None, where: str) -> tuple[FixtureCase, ...]:
    fixtures = folder / FIXTURES_DIR
    recordings = {p.name for p in fixtures.glob("*.json")} if fixtures.is_dir() else set()
    cases_file = fixtures / FIXTURE_CASES
    if not cases_file.is_file():
        if recordings:
            raise ConfigError(f"{where}: recordings need {FIXTURES_DIR}/{FIXTURE_CASES}")
        return ()
    cases_where = f"{where}/{FIXTURES_DIR}/{FIXTURE_CASES}"
    try:
        raw = yaml.safe_load(cases_file.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        raise ConfigError(f"{cases_where}: not valid yaml ({error})") from None
    if not isinstance(raw, list):
        raise ConfigError(f"{cases_where}: must be a list of cases")
    cases = tuple(
        validated(FixtureCase, item, f"{cases_where} case {number}")
        for number, item in enumerate(raw, start=1)
    )
    granted = _granted(tools)
    used: set[str] = set()
    for number, case in enumerate(cases, start=1):
        if case.tool not in granted:
            raise ConfigError(f"{cases_where} case {number}: {case.tool} is not granted")
        missing = [name for name in case.files if name not in recordings]
        if missing:
            raise ConfigError(f"{cases_where} case {number}: no file {', '.join(missing)}")
        used.update(case.files)
    unused = sorted(recordings - used)
    if unused:
        raise ConfigError(f"{cases_where}: no case uses {', '.join(unused)}")
    return cases


def _extractor(
    folder: Path, front: SkillFrontMatter, tools: SkillTools | None, where: str
) -> SkillExtractor | None:
    if front.extractor is None:
        return None
    try:
        raw = yaml.safe_load(_file(folder, front.extractor, where))
    except yaml.YAMLError as error:
        raise ConfigError(f"{where}: {front.extractor} is not valid yaml ({error})") from None
    extractor = validated(SkillExtractor, raw, f"{where}/{front.extractor}")
    granted = set(tools.read_grants()) if tools is not None else set()
    for call in extractor.calls:
        if call.tool not in granted:
            raise ConfigError(f"{where}/{front.extractor}: {call.tool} is not a read grant")
    return extractor


def _expected_output(path: Path, front: SkillFrontMatter, where: str) -> None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        raise ConfigError(f"{where} is not valid JSON") from None
    validated(skill_output_model(front), data, where)


def _evals(
    folder: Path, front: SkillFrontMatter, extractor: SkillExtractor | None, where: str
) -> SkillEvals | None:
    evals_dir = folder / EVALS_DIR
    if not evals_dir.is_dir():
        if front.extract_mode is ExtractMode.AGENTIC:
            raise ConfigError(
                f"{where}: an agentic skill needs eval cases in {EVALS_DIR}/{EVALS_FILE}"
            )
        return None
    cases_file = evals_dir / EVALS_FILE
    evals_where = f"{where}/{EVALS_DIR}/{EVALS_FILE}"
    if not cases_file.is_file():
        raise ConfigError(f"{where}: {EVALS_DIR}/{EVALS_FILE} not found")
    if front.canonical is None:
        raise ConfigError(f"{where}: eval cases need a canonical output")
    try:
        raw = yaml.safe_load(cases_file.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        raise ConfigError(f"{evals_where}: not valid yaml ({error})") from None
    evals = validated(SkillEvals, raw, evals_where)
    inputs = set(extractor.inputs) if extractor is not None else set()
    for case in evals.cases:
        path = evals_dir / case.expected
        if not path.is_file():
            raise ConfigError(f"{evals_where} case {case.id}: no file {EVALS_DIR}/{case.expected}")
        _expected_output(path, front, f"{where}/{EVALS_DIR}/{case.expected}")
        if missing := sorted(inputs - set(case.scope)):
            raise ConfigError(
                f"{evals_where}: case {case.id} scope lacks extractor inputs: {', '.join(missing)}"
            )
    files = {p.name for p in evals_dir.iterdir() if p.is_file()} - {EVALS_FILE}
    if unused := sorted(files - {case.expected for case in evals.cases}):
        raise ConfigError(f"{evals_where}: no case uses {', '.join(unused)}")
    return evals


def load_skill(skills_root: Path, folder: Path) -> Skill:
    where = (
        folder.relative_to(skills_root).as_posix()
        if folder.is_relative_to(skills_root)
        else str(folder)
    )
    skill_file = folder / SKILL_FILE
    if not skill_file.is_file():
        raise ConfigError(f"{where}: {SKILL_FILE} not found")
    meta, body = split_front_matter(skill_file.read_text(encoding="utf-8"), f"{where}/{SKILL_FILE}")
    front = validated(SkillFrontMatter, meta, f"{where}/{SKILL_FILE}")
    expected = Path("providers", front.provider, front.domain.value, front.name).as_posix()
    if where != expected:
        raise ConfigError(f"{where}: a skill for {front.entity} belongs in {expected}")
    _check_body(front, body, where)
    tools = None
    if front.tools is not None:
        try:
            raw = yaml.safe_load(_file(folder, front.tools, where))
        except yaml.YAMLError as error:
            raise ConfigError(f"{where}: {front.tools} is not valid yaml ({error})") from None
        tools = validated(SkillTools, raw or {}, f"{where}/{front.tools}")
    schema = _schema(folder, front, where)
    extractor = _extractor(folder, front, tools, where)
    evals = _evals(folder, front, extractor, where)
    return Skill(
        folder, front, body, tools, schema, _fixture_cases(folder, tools, where), extractor, evals
    )


def _schema_text(schema: Mapping[str, JsonValue]) -> str:
    return json.dumps(schema, indent=2, ensure_ascii=False) + "\n"


# Same content, as the loader compares it; formatting is not checked.
def _current(target: Path, schema: Mapping[str, JsonValue]) -> bool:
    if not target.is_file():
        return False
    try:
        return bool(json.loads(target.read_text(encoding="utf-8")) == schema)
    except json.JSONDecodeError:
        return False


# Writes schema.json for every skill that names a canonical type; with check, only reports.
def export_skill_schemas(skills_root: Path, *, check: bool) -> list[str]:
    problems: list[str] = []
    for skill_file in sorted(skills_root.glob(f"providers/*/*/*/{SKILL_FILE}")):
        where = skill_file.relative_to(skills_root).as_posix()
        meta, _ = split_front_matter(skill_file.read_text(encoding="utf-8"), where)
        front = validated(SkillFrontMatter, meta, where)
        if front.canonical is None or front.schema_file is None:
            continue
        target = skill_file.parent / front.schema_file
        schema = skill_output_schema(front)
        if _current(target, schema):
            continue
        if check:
            problems.append(f"{target.relative_to(skills_root).as_posix()} is out of date")
        else:
            target.write_text(_schema_text(schema), encoding="utf-8")
    return problems
