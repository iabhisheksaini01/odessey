from collections import Counter
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Annotated, ClassVar, Literal, Self

import yaml
from pydantic import Field, ValidationError, model_validator

from urmp_contracts.api_coverage import ApiCoverage, Handling
from urmp_contracts.base import ContractModel
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.errors import ConfigError, describe_validation_error
from urmp_contracts.ids import NonEmpty, RunId, Slug
from urmp_contracts.topology import LedgerRef, ProjectFacts

# The source's discovery domains (doc 10, 7.2; ADR-045): for each domain its order, the domains
# it depends on and the entities a full discovery covers, each with the API groups it reads.
# The catalog is data in the skill pack, one per source provider; an entity is covered once the
# pack holds a skill for it. The Org Supervisor proposes the hierarchy and any skips from it,
# and a human approves both.
DOMAINS_FILE = "domains.yaml"
EntityPart = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]*$")]
ApiGroupRef = Annotated[str, Field(pattern=r"^[a-z0-9-]+/[a-z0-9-]+$")]
SOURCE_HANDLINGS = frozenset({Handling.ENTITY, Handling.BULK, Handling.EVIDENCE})
SkipTarget = Annotated[str, Field(pattern=r"^(domain|entity):[a-z][a-z-]*(\.[a-z][a-z0-9-]*)?$")]
Reason = Annotated[str, Field(min_length=1, max_length=600)]


def _repeated(values: Iterable[str]) -> list[str]:
    return sorted(value for value, n in Counter(values).items() if n > 1)


class DomainEntry(ContractModel):
    order: Annotated[int, Field(gt=0)]
    depends_on: tuple[Domain, ...] = ()
    # An entity with no API group is one no API exposes; its skill asks a human (ADR-049).
    entities: Annotated[Mapping[EntityPart, tuple[ApiGroupRef, ...]], Field(min_length=1)]


class DomainCatalog(ContractModel):
    provider: Slug
    domains: Mapping[Domain, DomainEntry]

    # A dependency runs in an earlier order, so the orders alone keep it first.
    @model_validator(mode="after")
    def _dependencies_run_first(self) -> Self:
        for domain, entry in self.domains.items():
            for needed in entry.depends_on:
                before = self.domains.get(needed)
                if before is None:
                    raise ValueError(f"{domain} depends on {needed}, which is not listed")
                if before.order >= entry.order:
                    raise ValueError(
                        f"{domain} (order {entry.order}) depends on {needed} "
                        f"(order {before.order}), which must run earlier"
                    )
        return self

    def entity_names(self) -> frozenset[str]:
        return frozenset(f"{d}.{e}" for d, entry in self.domains.items() for e in entry.entities)


def domains_path(root: Path, provider: str) -> Path:
    return root / "providers" / provider / DOMAINS_FILE


def load_domain_catalog(root: Path, provider: str) -> DomainCatalog:
    path = domains_path(root, provider)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"{provider} has no domain catalog ({DOMAINS_FILE})") from None
    except yaml.YAMLError as error:
        raise ConfigError(f"{provider} domain catalog is not YAML: {error}") from None
    if not isinstance(raw, dict):
        raise ConfigError(f"{provider} domain catalog is not a mapping")
    try:
        return DomainCatalog.model_validate({**raw, "provider": provider})
    except ValidationError as error:
        raise ConfigError(
            f"{provider} domain catalog: {describe_validation_error(error)}"
        ) from None


# One domain as the Org Supervisor sees it: its place in the catalog and which of its entities
# the pack has a skill for.
class DomainCoverage(ContractModel):
    domain: Domain
    order: Annotated[int, Field(gt=0)]
    depends_on: tuple[Domain, ...] = ()
    covered: tuple[EntityPart, ...] = ()
    missing: tuple[EntityPart, ...] = ()

    @property
    def planned(self) -> bool:
        return bool(self.covered)


# The Org Supervisor's input: the catalog's coverage, and the run's facts per project from the
# topology reads, each traced to its ledger rows. Excluded projects are named, not described.
class OrgEvidence(ContractModel):
    tenant: Slug
    run_id: RunId
    domains: Annotated[tuple[DomainCoverage, ...], Field(min_length=1)]
    projects: tuple[ProjectFacts, ...] = ()
    excluded_projects: tuple[NonEmpty, ...] = ()
    evidence: tuple[LedgerRef, ...] = ()

    @model_validator(mode="after")
    def _domains_once(self) -> Self:
        repeated = _repeated([d.domain for d in self.domains])
        if repeated:
            raise ValueError(f"domains listed more than once: {', '.join(repeated)}")
        return self

    def refs(self) -> frozenset[str]:
        return frozenset({*self.evidence, *(r for p in self.projects for r in p.evidence)})

    def find(self, domain: str) -> DomainCoverage | None:
        return next((d for d in self.domains if d.domain == domain), None)

    def planned(self) -> tuple[DomainCoverage, ...]:
        return tuple(d for d in self.domains if d.planned)


class DomainOrder(ContractModel):
    domain: Domain
    order: Annotated[int, Field(gt=0)]
    reason: Reason


class SkipProposal(ContractModel):
    target: SkipTarget
    reason: Reason
    evidence: Annotated[tuple[LedgerRef, ...], Field(min_length=1)]

    @property
    def kind(self) -> Literal["domain", "entity"]:
        return "domain" if self.target.startswith("domain:") else "entity"

    @property
    def name(self) -> str:
        return self.target.split(":", 1)[1]


# The hierarchy the Org Supervisor proposes for the planned domains, and what it would skip.
class OrgProposal(ContractModel):
    schema_version: ClassVar[str] = "1.0.0"
    orders: Annotated[tuple[DomainOrder, ...], Field(min_length=1)]
    skips: tuple[SkipProposal, ...] = ()
    summary: Reason

    @model_validator(mode="after")
    def _once_each(self) -> Self:
        repeated = _repeated([o.domain for o in self.orders])
        repeated += _repeated([s.target for s in self.skips])
        if repeated:
            raise ValueError(f"listed more than once: {', '.join(repeated)}")
        return self

    def order_of(self, domain: str) -> int | None:
        return next((o.order for o in self.orders if o.domain == domain), None)


# The catalog against the API classification: each source group is classified as read (entity,
# bulk or evidence) in the same domain, and every entity group is read by some catalog entity, so
# nothing worth migrating is left out of the plan.
def catalog_problems(catalog: DomainCatalog, coverage: ApiCoverage) -> list[str]:
    entries = {f"{area}/{group}": entry for (area, group), entry in coverage.entries().items()}
    found: list[str] = []
    claimed: set[str] = set()
    for domain, entry in catalog.domains.items():
        for entity, sources in entry.entities.items():
            for source in sources:
                claimed.add(source)
                group = entries.get(source)
                if group is None:
                    found.append(f"{domain}.{entity} reads {source}, which is not classified")
                elif group.handling not in SOURCE_HANDLINGS:
                    found.append(f"{domain}.{entity} reads {source}, a {group.handling} group")
                elif group.domain != domain:
                    found.append(f"{domain}.{entity} reads {source}, a {group.domain} group")
    for name, group in sorted(entries.items()):
        if group.handling is Handling.ENTITY and name not in claimed:
            found.append(f"{name} is an entity group that no catalog entity reads")
    return found
