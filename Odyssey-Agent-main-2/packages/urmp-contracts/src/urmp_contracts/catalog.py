from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Self

import yaml
from pydantic import Field, ValidationError, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.errors import ConfigError, describe_validation_error
from urmp_contracts.ids import NonEmpty
from urmp_contracts.reconcile import ReconcileClass

CATALOG_FILE = Path("plan") / "catalog.yaml"

Text = Annotated[str, Field(min_length=1, max_length=300)]


class Named(ContractModel):
    name: Annotated[str, Field(min_length=1, max_length=60)]
    text: Text


class DecisionKind(ContractModel):
    prefix: Annotated[str, Field(pattern=r"^dec:[A-Za-z0-9._:-]*$")]
    title: Annotated[str, Field(min_length=1, max_length=80)]
    options: dict[NonEmpty, Text] = Field(default_factory=dict)


# What people see next to the platform's data (ADR-079): level names, what each reconcile class
# means, and what each decision's options do.
class Catalog(ContractModel):
    levels: dict[Annotated[int, Field(ge=0, le=11)], Named]
    classifications: dict[ReconcileClass, Named]
    decisions: tuple[DecisionKind, ...]

    @model_validator(mode="after")
    def _prefixes_once(self) -> Self:
        seen = [d.prefix for d in self.decisions]
        if len(seen) != len(set(seen)):
            raise ValueError("a decision prefix is listed more than once")
        return self

    # The longest prefix wins, so "dec:topology:project:" is not read as "dec:topology".
    def decision(self, decision_id: str) -> DecisionKind | None:
        found = [d for d in self.decisions if decision_id.startswith(d.prefix)]
        return max(found, key=lambda d: len(d.prefix)) if found else None

    def option_texts(
        self, decision_id: str, options: Mapping[str, str] | None = None
    ) -> dict[str, str]:
        kind = self.decision(decision_id)
        return {**(kind.options if kind else {}), **(options or {})}


def load_catalog(root: Path) -> Catalog:
    path = root / CATALOG_FILE
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"the pack has no catalog ({CATALOG_FILE})") from None
    except yaml.YAMLError as error:
        raise ConfigError(f"{CATALOG_FILE} is not YAML: {error}") from None
    try:
        return Catalog.model_validate(raw)
    except ValidationError as error:
        raise ConfigError(f"{CATALOG_FILE}: {describe_validation_error(error)}") from None
