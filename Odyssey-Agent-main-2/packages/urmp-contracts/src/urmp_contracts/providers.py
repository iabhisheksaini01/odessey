from collections import Counter
from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import UUID

import yaml
from pydantic import Field, ValidationError, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.errors import ConfigError, describe_validation_error
from urmp_contracts.ids import NonEmpty, RunId, Slug
from urmp_contracts.runs import Endpoint

# What a run talks to (doc 10, 6.1; ADR-040): resolved from the providers' own APIs before any
# agent runs, with the constraints that follow from it. A hard stop waits for a human to accept
# it or stop the run.

ConstraintId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$", max_length=64)]
# The scale-unit code table, in the skill pack, so a run pins the table it was resolved with.
REGIONS_FILE = "providers/azure-devops/regions.yaml"
ScaleUnitCode = Annotated[str, Field(pattern=r"^[a-z]+$")]


class AdoRegion(ContractModel):
    region: NonEmpty
    geography: NonEmpty


class AdoRegions(ContractModel):
    scale_unit_codes: dict[ScaleUnitCode, AdoRegion]


def load_ado_regions(path: Path) -> AdoRegions:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"region table not found: {path}") from None
    try:
        return AdoRegions.model_validate(yaml.safe_load(text))
    except yaml.YAMLError:
        raise ConfigError(f"region table {path.name} is not valid yaml") from None
    except ValidationError as error:
        raise ConfigError(
            f"invalid region table {path.name}: {describe_validation_error(error)}"
        ) from None


class SourceProvider(ContractModel):
    endpoint: Endpoint
    flavor: Literal["cloud", "server"]
    deployment_type: NonEmpty
    scale_unit: NonEmpty | None
    region: NonEmpty | None
    geography: NonEmpty | None
    tenant_id: UUID | None


TargetFlavor = Literal["ghec", "ghes", "github"]


class TargetProvider(ContractModel):
    endpoint: Endpoint
    flavor: TargetFlavor
    org_id: Annotated[int, Field(gt=0)]
    plan: NonEmpty | None
    emu: bool
    geography: NonEmpty


class Constraint(ContractModel):
    id: ConstraintId
    hard_stop: bool
    message: Annotated[str, Field(min_length=1, max_length=1000)]


class ProviderResolution(ContractModel):
    tenant: Slug
    run_id: RunId
    source: SourceProvider
    target: TargetProvider
    constraints: tuple[Constraint, ...]

    @model_validator(mode="after")
    def _constraints_are_unique(self) -> Self:
        repeated = sorted(i for i, n in Counter(c.id for c in self.constraints).items() if n > 1)
        if repeated:
            raise ValueError(f"constraints listed more than once: {', '.join(repeated)}")
        return self

    def hard_stops(self) -> tuple[Constraint, ...]:
        return tuple(c for c in self.constraints if c.hard_stop)
