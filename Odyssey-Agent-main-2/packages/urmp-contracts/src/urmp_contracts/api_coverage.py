import json
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Annotated, ClassVar, Self

import yaml
from pydantic import AfterValidator, Field, ValidationError, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.canonical.entity import CanonicalEntity, Domain, sorted_unique
from urmp_contracts.errors import ConfigError
from urmp_contracts.ids import NonEmpty, Slug

GroupKey = tuple[str, str]


class ApiGroup(ContractModel):
    title: NonEmpty
    operations: Annotated[tuple[Slug, ...], Field(min_length=1)]


class ApiArea(ContractModel):
    title: NonEmpty
    groups: Annotated[dict[Slug, ApiGroup], Field(min_length=1)]


# The provider's REST reference as published, one entry per resource group. Refreshed by a
# script, never edited by hand.
class ApiSnapshot(ContractModel):
    schema_version: ClassVar[str] = "1.0.0"
    provider: Slug
    api_version: NonEmpty
    source: NonEmpty
    areas: Annotated[dict[Slug, ApiArea], Field(min_length=1)]

    def group_keys(self) -> tuple[GroupKey, ...]:
        return tuple(
            sorted((area, group) for area, entry in self.areas.items() for group in entry.groups)
        )


class Handling(StrEnum):
    ENTITY = "entity"
    EVIDENCE = "evidence"
    BULK = "bulk"
    GEI = "gei"
    NOT_NEEDED = "not_needed"
    GAP = "gap"


class SourceAccess(StrEnum):
    NONE = "none"
    READ = "read"
    READ_AND_CUTOVER = "read_and_cutover"


READ_HANDLINGS = frozenset({Handling.ENTITY, Handling.EVIDENCE})
CanonicalNames = Annotated[tuple[NonEmpty, ...], AfterValidator(sorted_unique)]


class GroupCoverage(ContractModel):
    domain: Domain | None = None
    handling: Handling
    access: SourceAccess
    canonical: CanonicalNames = ()
    reason: NonEmpty | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.handling is Handling.NOT_NEEDED:
            if self.domain or self.access is not SourceAccess.NONE or self.canonical:
                raise ValueError("not_needed groups have no domain, no access and no types")
        elif self.domain is None:
            raise ValueError("a domain is required unless the group is not_needed")
        if self.handling in {Handling.NOT_NEEDED, Handling.GAP} and not self.reason:
            raise ValueError(f"{self.handling} groups need a reason")
        if self.canonical and self.handling is not Handling.ENTITY:
            raise ValueError("only entity groups name canonical types")
        if self.handling in READ_HANDLINGS and self.access is SourceAccess.NONE:
            raise ValueError(f"{self.handling} groups need read access")
        return self


class ApiCoverage(ContractModel):
    schema_version: ClassVar[str] = "1.0.0"
    provider: Slug
    api_version: NonEmpty
    # Canonical types an engine computes from other records instead of reading from an API.
    derived: dict[NonEmpty, NonEmpty]
    areas: dict[Slug, dict[Slug, GroupCoverage]]

    def entries(self) -> dict[GroupKey, GroupCoverage]:
        return {
            (area, group): entry
            for area, groups in self.areas.items()
            for group, entry in groups.items()
        }


def coverage_problems(
    snapshot: ApiSnapshot,
    coverage: ApiCoverage,
    catalog: Mapping[str, type[CanonicalEntity]],
) -> list[str]:
    found: list[str] = []
    if (coverage.provider, coverage.api_version) != (snapshot.provider, snapshot.api_version):
        found.append(
            f"coverage is for {coverage.provider} {coverage.api_version} "
            f"but the snapshot is {snapshot.provider} {snapshot.api_version}"
        )
    entries = coverage.entries()
    found += _membership_problems(set(snapshot.group_keys()), set(entries))
    found += _type_problems(entries, catalog)
    found += _source_problems(entries, coverage.derived, catalog)
    return sorted(found)


def _label(key: GroupKey) -> str:
    return "/".join(key)


def _membership_problems(published: set[GroupKey], classified: set[GroupKey]) -> list[str]:
    missing = [f"{_label(k)} is in the snapshot but not classified" for k in published - classified]
    stale = [f"{_label(k)} is classified but not in the snapshot" for k in classified - published]
    return missing + stale


def _type_problems(
    entries: Mapping[GroupKey, GroupCoverage],
    catalog: Mapping[str, type[CanonicalEntity]],
) -> list[str]:
    built = {model.domain for model in catalog.values()}
    found: list[str] = []
    for key, entry in entries.items():
        if entry.handling is Handling.ENTITY and entry.domain in built and not entry.canonical:
            found.append(
                f"{_label(key)} is an entity group in built domain {entry.domain} but names no type"
            )
        for name in entry.canonical:
            model = catalog.get(name)
            if model is None:
                found.append(f"{_label(key)} names unknown canonical type {name!r}")
            elif model.domain != entry.domain:
                found.append(
                    f"{_label(key)} is domain {entry.domain} but {name!r} belongs to {model.domain}"
                )
    return found


def _source_problems(
    entries: Mapping[GroupKey, GroupCoverage],
    derived: Mapping[str, str],
    catalog: Mapping[str, type[CanonicalEntity]],
) -> list[str]:
    sources: dict[str, list[str]] = {}
    for key, entry in entries.items():
        for name in entry.canonical:
            sources.setdefault(name, []).append(_label(key))
    found = [
        f"derived type {name!r} is not in the catalog" for name in derived if name not in catalog
    ]
    for name in catalog:
        read_from = sorted(sources.get(name, []))
        if name in derived and read_from:
            found.append(
                f"canonical type {name!r} is both derived and read from {', '.join(read_from)}"
            )
        elif name not in derived and not read_from:
            found.append(f"canonical type {name!r} has no source group and is not derived")
    return found


def load_api_snapshot(path: Path) -> ApiSnapshot:
    try:
        return ApiSnapshot.model_validate(json.loads(_read(path)))
    except (json.JSONDecodeError, ValidationError) as error:
        raise ConfigError(f"invalid api snapshot {path.name}: {error}") from None


def load_api_coverage(path: Path) -> ApiCoverage:
    try:
        return ApiCoverage.model_validate(yaml.safe_load(_read(path)))
    except (yaml.YAMLError, ValidationError) as error:
        raise ConfigError(f"invalid api coverage {path.name}: {error}") from None


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"file not found: {path}") from None
