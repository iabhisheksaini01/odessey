from pathlib import Path
from typing import Annotated, ClassVar, Literal, Self

import yaml
from pydantic import AwareDatetime, Field, JsonValue, ValidationError, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.canonical.entity import Lowering
from urmp_contracts.errors import ConfigError, describe_validation_error
from urmp_contracts.ids import NonEmpty, Sha256Digest

# The rule library (doc 10, Phase 11; ADR-063): rules agents proposed and humans approved after
# a sandbox run, so the next migration needs less AI. The pack's map.yaml rules stay versioned
# files; the library holds only learned rules. A version never changes once stored; a change is
# a new version and a new validation.
EMBED_DIMENSIONS = 1024
RuleId = Annotated[str, Field(pattern=r"^rule:[A-Za-z0-9._:@>{}()/-]+$", max_length=256)]
RuleKind = Literal["mapping", "permission", "process", "pipeline", "dag"]
RuleStatus = Literal["pending_validation", "pending_approval", "approved", "rejected", "deprecated"]
# not_run: the case never tested the behaviour (a setup or tool error), so it proves nothing.
CaseOutcome = Literal["passed", "failed", "not_run"]
# tenant:<slug> for a client's own rules, global for anonymized, opt-in ones.
RuleScope = Annotated[str, Field(pattern=r"^(global|tenant:[a-z0-9]+(?:-[a-z0-9]+)*)$")]
ProviderPair = Annotated[str, Field(pattern=r"^[a-z0-9-]+->[a-z0-9-]+$")]
Version = Annotated[int, Field(ge=1)]

# Status moves only forward along these edges; the database enforces the same (ADR-063).
TRANSITIONS: dict[RuleStatus, frozenset[RuleStatus]] = {
    "pending_validation": frozenset({"pending_approval", "rejected"}),
    "pending_approval": frozenset({"approved", "rejected"}),
    "approved": frozenset({"deprecated"}),
    "rejected": frozenset(),
    "deprecated": frozenset(),
}


# Which agent, model and prompt proposed the rule (AI governance).
class RuleOrigin(ContractModel):
    agent: NonEmpty
    run_id: NonEmpty
    model: NonEmpty
    prompt_version: NonEmpty


class RuleRef(ContractModel):
    rule_id: RuleId
    version: Version

    def __str__(self) -> str:
        return f"{self.rule_id}@{self.version}"


# One version of a rule as proposed: what it matches, what it emits, where it applies. evidence
# is the text the similarity search embeds: a summary of the construct, never personal data.
class RuleVersion(ContractModel):
    schema_version: ClassVar[str] = "1.0.0"
    rule_id: RuleId
    version: Version
    kind: RuleKind
    source_signature: NonEmpty
    provider_pair: ProviderPair
    scope: RuleScope
    emit: dict[NonEmpty, JsonValue]
    lowering: Lowering
    origin: RuleOrigin
    evidence: Annotated[str, Field(min_length=1, max_length=4000)]


# A stored version with where it stands.
class StoredRule(ContractModel):
    rule: RuleVersion
    status: RuleStatus
    approved_by: NonEmpty | None = None
    approved_at: AwareDatetime | None = None
    deprecated_by: RuleRef | None = None
    passed_validations: Annotated[int, Field(ge=0)] = 0
    failed_validations: Annotated[int, Field(ge=0)] = 0

    @model_validator(mode="after")
    def _approval_fits_status(self) -> Self:
        approved = self.status in ("approved", "deprecated")
        if approved != (self.approved_by is not None):
            raise ValueError("approved_by is set exactly when the rule was approved")
        if (self.status == "deprecated") != (self.deprecated_by is not None):
            raise ValueError("deprecated_by is set exactly when the rule is deprecated")
        return self


# One sandbox scenario's result for one rule version; append-only.
class RuleValidation(ContractModel):
    rule_id: RuleId
    version: Version
    sandbox_run_id: NonEmpty
    scenario: NonEmpty
    result: CaseOutcome
    evidence_ref: NonEmpty | None = None
    at: AwareDatetime


class RuleEmbedding(ContractModel):
    rule_id: RuleId
    version: Version
    model: NonEmpty
    vector: Annotated[tuple[float, ...], Field(min_length=EMBED_DIMENSIONS,
                                               max_length=EMBED_DIMENSIONS)]  # fmt: skip
    text_sha256: Sha256Digest


# A rule the similarity search found, with its cosine similarity to the query.
class RuleNeighbour(ContractModel):
    rule: StoredRule
    similarity: Annotated[float, Field(ge=-1.0, le=1.0)]


RuleOutcome = Literal["found", "candidate", "miss"]


# One approved rule the search returned: exact (similarity None) or similar.
class RuleHit(ContractModel):
    rule: RuleRef
    lowering: Lowering
    emit: dict[NonEmpty, JsonValue]
    evidence: NonEmpty
    similarity: Annotated[float, Field(ge=-1.0, le=1.0)] | None = None
    approved_by: NonEmpty
    passed_validations: Annotated[int, Field(ge=0)]
    failed_validations: Annotated[int, Field(ge=0)]

    @classmethod
    def of(cls, stored: StoredRule, similarity: float | None = None) -> Self:
        if stored.approved_by is None:
            raise ValueError(f"{stored.rule.rule_id} is not approved")
        rule = stored.rule
        return cls(
            rule=RuleRef(rule_id=rule.rule_id, version=rule.version), lowering=rule.lowering,
            emit=rule.emit, evidence=rule.evidence, similarity=similarity,
            approved_by=stored.approved_by, passed_validations=stored.passed_validations,
            failed_validations=stored.failed_validations,
        )  # fmt: skip

    # What the Mapping Agent may see of an example: no approver.
    def for_model(self) -> dict[str, JsonValue]:
        return self.model_dump(
            mode="json", include={"rule", "lowering", "emit", "evidence", "similarity"}
        )


# search_existing_rule's answer for one item (doc 10, 11.2; ADR-064): found (an approved rule
# for its exact signature), candidate (a similar one, which still needs a sandbox run here) or
# miss. Examples are similar rules below the candidate line, for the Mapping Agent.
class RuleMatch(ContractModel):
    outcome: RuleOutcome
    evidence_sha256: Sha256Digest
    hit: RuleHit | None = None
    examples: tuple[RuleHit, ...] = ()
    # Why a found or candidate rule was set aside for the agent, such as an emit that does not
    # fit this item.
    set_aside: NonEmpty | None = None

    @model_validator(mode="after")
    def _hit_fits_outcome(self) -> Self:
        if (self.outcome == "miss") != (self.hit is None):
            raise ValueError("a found or candidate match has a hit; a miss has none")
        if self.outcome == "found" and self.hit is not None and self.hit.similarity is not None:
            raise ValueError("a found rule matched exactly and has no similarity")
        if self.outcome == "candidate" and self.hit is not None and self.hit.similarity is None:
            raise ValueError("a candidate rule has its similarity")
        return self


# The pack's seed rules (doc 10, 11.4; ADR-066): rules the library starts with, tenant-free and
# global. Each is stored pending validation and goes through the sandbox and a rule approver
# like a learned rule; a seed is knowledge, not an exemption.
SEEDS_DIR = Path("rules") / "seed"


class SeedRule(ContractModel):
    rule_id: RuleId
    kind: RuleKind
    source_signature: NonEmpty
    lowering: Lowering
    emit: dict[NonEmpty, JsonValue]


def load_seed_rules(root: Path) -> tuple[SeedRule, ...]:
    found = []
    for path in sorted((root / SEEDS_DIR).glob("*.yaml")):
        where = (SEEDS_DIR / path.name).as_posix()
        try:
            found.append(SeedRule.model_validate(yaml.safe_load(path.read_text("utf-8"))))
        except yaml.YAMLError as error:
            raise ConfigError(f"{where} is not YAML: {error}") from None
        except ValidationError as error:
            raise ConfigError(f"{where}: {describe_validation_error(error)}") from None
    ids = [seed.rule_id for seed in found]
    if len(set(ids)) != len(ids):
        raise ConfigError("two seed rules share a rule_id")
    return tuple(found)
