from pathlib import Path
from typing import Annotated, ClassVar, Literal, Self

import yaml
from pydantic import Field, JsonValue, ValidationError, model_validator

from urmp_contracts.access_run import AccessSummary
from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import ArtifactRef
from urmp_contracts.errors import ConfigError, describe_validation_error
from urmp_contracts.human import HumanAnswer
from urmp_contracts.ids import NonEmpty, RunId, Sha256Digest, Slug
from urmp_contracts.mapping_proposals import DecidedMapping
from urmp_contracts.waves import WavesSummary

# The plan review (doc 10, 10.5; ADR-061). A rule gathers what an approver should look at into an
# evidence pack, each item with an id; review rules from the pack turn items into findings, and
# the Plan Reviewer Agent may add findings that cite items. It cannot drop or soften a rule's.
# critical: the plan cannot be approved and must change (ADR-062); high: approvers acknowledge it.
Severity = Literal["critical", "high", "medium", "low"]
SEVERITY_ORDER: dict[str, int] = {"critical": 0, "high": 1, "medium": 2, "low": 3}
MAX_FINDINGS = 20


class EvidenceItem(ContractModel):
    id: Annotated[str, Field(pattern=r"^[a-z_]+:[0-9]+$")]
    kind: NonEmpty
    summary: NonEmpty
    facts: dict[NonEmpty, JsonValue] = Field(default_factory=dict)
    # Facts about a person: shown to approvers in findings, never sent to the model (ADR-061).
    private: tuple[NonEmpty, ...] = ()

    @model_validator(mode="after")
    def _private_facts_exist(self) -> Self:
        if not set(self.private) <= set(self.facts):
            raise ValueError("private names a fact the item lacks")
        return self

    def withheld(self) -> "EvidenceItem":
        facts = {k: ("withheld" if k in self.private else v) for k, v in self.facts.items()}
        return self.model_copy(update={"facts": facts})


class PlanEvidence(ContractModel):
    tenant: Slug
    run_id: RunId
    items: tuple[EvidenceItem, ...] = ()

    def ids(self) -> set[str]:
        return {item.id for item in self.items}

    # What the model may see: every private fact withheld.
    def for_model(self) -> "PlanEvidence":
        return self.model_copy(update={"items": tuple(i.withheld() for i in self.items)})


class Finding(ContractModel):
    id: Annotated[str, Field(pattern=r"^(rule|agent):[a-z0-9_.-]+$")]
    severity: Severity
    domain: NonEmpty
    issue: NonEmpty
    suggestion: NonEmpty
    evidence: tuple[NonEmpty, ...] = Field(min_length=1)
    source: Literal["rule", "agent"]


# What the agent submits: findings beyond the rules', each citing evidence items.
class ProposedFinding(ContractModel):
    severity: Severity
    domain: NonEmpty
    issue: NonEmpty
    suggestion: NonEmpty
    evidence: tuple[NonEmpty, ...] = Field(min_length=1)


class PlanReview(ContractModel):
    schema_version: ClassVar[str] = "1.1.0"
    findings: tuple[ProposedFinding, ...] = Field(default=(), max_length=MAX_FINDINGS)
    summary: NonEmpty


# A human's choice about a desired object before it was planned (ADR-070), for the review.
class SourceChoice(ContractModel):
    target: NonEmpty
    choice: NonEmpty
    by: NonEmpty


class ReviewPlan(ContractModel):
    tenant: Slug
    run_id: RunId
    pack: NonEmpty
    dry_run: ArtifactRef
    waves: WavesSummary | None = None
    access: AccessSummary | None = None
    mappings: tuple[DecidedMapping, ...] = ()
    answers: tuple[HumanAnswer, ...] = ()
    source_choices: tuple[SourceChoice, ...] = ()


class PlanReviewResult(ContractModel):
    tenant: Slug
    run_id: RunId
    findings: tuple[Finding, ...] = ()
    # Whether the agent added to the rules' findings, or its fallback (none) applied, and why.
    source: Literal["agent", "fallback"]
    reason: NonEmpty | None = None
    review_sha256: Sha256Digest
    evidence: ArtifactRef

    @model_validator(mode="after")
    def _ids_are_unique(self) -> Self:
        ids = [f.id for f in self.findings]
        if len(ids) != len(set(ids)):
            raise ValueError("a finding id appears twice")
        return self

    # The findings an approver must acknowledge by id.
    def must_acknowledge(self) -> tuple[str, ...]:
        return tuple(f.id for f in self.findings if f.severity == "high")

    # The findings no approval can pass: the plan must change.
    def critical(self) -> tuple[str, ...]:
        return tuple(f.id for f in self.findings if f.severity == "critical")


# The review rules (ADR-061): pack data, like the lane rules. For each evidence item the first
# rule of its kind whose conditions match its facts gives a finding; an item no rule matches
# gives none, though the agent may still cite it. Templates name the item's summary and facts.
REVIEW_FILE = Path("plan") / "review.yaml"


class ReviewRule(ContractModel):
    id: Annotated[str, Field(pattern=r"^[a-z0-9_.-]+$")]
    kind: NonEmpty
    when: dict[NonEmpty, JsonValue] = Field(default_factory=dict)
    severity: Severity
    domain: NonEmpty
    issue: NonEmpty
    suggestion: NonEmpty


class ReviewRules(ContractModel):
    rules: Annotated[tuple[ReviewRule, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _ids_are_unique(self) -> Self:
        ids = [r.id for r in self.rules]
        if len(ids) != len(set(ids)):
            raise ValueError("a review rule id appears twice")
        return self


def load_review_rules(root: Path) -> ReviewRules:
    path = root / REVIEW_FILE
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"the pack has no review rules ({REVIEW_FILE})") from None
    except yaml.YAMLError as error:
        raise ConfigError(f"{REVIEW_FILE} is not YAML: {error}") from None
    try:
        return ReviewRules.model_validate(raw)
    except ValidationError as error:
        raise ConfigError(f"{REVIEW_FILE}: {describe_validation_error(error)}") from None
