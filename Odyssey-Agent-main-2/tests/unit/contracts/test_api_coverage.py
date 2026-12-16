from collections.abc import Mapping
from typing import Any

import pytest
from pydantic import ValidationError
from urmp_contracts.api_coverage import (
    ApiCoverage,
    ApiSnapshot,
    GroupCoverage,
    coverage_problems,
)
from urmp_contracts.canonical.code import Repository
from urmp_contracts.canonical.entity import CanonicalEntity
from urmp_contracts.canonical.identity import Identity

pytestmark = pytest.mark.unit

CATALOG: Mapping[str, type[CanonicalEntity]] = {"repository": Repository, "identity": Identity}

SNAPSHOT: dict[str, Any] = {
    "provider": "azure-devops",
    "api_version": "7.2",
    "source": "https://learn.microsoft.com/toc.json",
    "areas": {
        "git": {
            "title": "Git",
            "groups": {
                "repositories": {"title": "Repositories", "operations": ["get", "list"]},
                "pull-request-labels": {"title": "Pull Request Labels", "operations": ["list"]},
            },
        },
        "graph": {
            "title": "Graph",
            "groups": {"users": {"title": "Users", "operations": ["list"]}},
        },
    },
}

REPOSITORIES = {
    "domain": "code",
    "handling": "entity",
    "access": "read_and_cutover",
    "canonical": ["repository"],
}
LABELS = {
    "domain": "code",
    "handling": "gap",
    "access": "read",
    "reason": "GEI does not list pull request labels",
}
USERS = {"domain": "identity", "handling": "entity", "access": "read", "canonical": ["identity"]}

COVERAGE: dict[str, Any] = {
    "provider": "azure-devops",
    "api_version": "7.2",
    "derived": {},
    "areas": {
        "git": {"repositories": REPOSITORIES, "pull-request-labels": LABELS},
        "graph": {"users": USERS},
    },
}


def problems(coverage: dict[str, Any]) -> list[str]:
    return coverage_problems(
        ApiSnapshot.model_validate(SNAPSHOT), ApiCoverage.model_validate(coverage), CATALOG
    )


def with_group(area: str, group: str, entry: dict[str, Any] | None) -> dict[str, Any]:
    areas = {name: dict(groups) for name, groups in COVERAGE["areas"].items()}
    if entry is None:
        del areas[area][group]
    else:
        areas.setdefault(area, {})[group] = entry
    return {**COVERAGE, "areas": areas}


def test_complete_coverage_has_no_problems() -> None:
    assert problems(COVERAGE) == []


def test_unclassified_group_is_reported() -> None:
    assert problems(with_group("git", "pull-request-labels", None)) == [
        "git/pull-request-labels is in the snapshot but not classified"
    ]


def test_group_missing_from_snapshot_is_reported() -> None:
    stale = with_group("git", "forks", {"domain": "code", "handling": "gei", "access": "none"})
    assert problems(stale) == ["git/forks is classified but not in the snapshot"]


def test_unknown_canonical_type_is_reported() -> None:
    entry = {**REPOSITORIES, "canonical": ["repository", "fork"]}
    assert problems(with_group("git", "repositories", entry)) == [
        "git/repositories names unknown canonical type 'fork'"
    ]


def test_canonical_type_from_another_domain_is_reported() -> None:
    entry = {**REPOSITORIES, "canonical": ["identity"]}
    found = problems(with_group("git", "repositories", entry))
    assert "git/repositories is domain code but 'identity' belongs to identity" in found


def test_entity_group_in_a_built_domain_must_name_types() -> None:
    entry = {**USERS, "canonical": []}
    found = problems(with_group("graph", "users", entry))
    assert "graph/users is an entity group in built domain identity but names no type" in found


def test_entity_group_in_an_unbuilt_domain_may_name_no_types_yet() -> None:
    labels = {"domain": "cicd", "handling": "entity", "access": "read"}
    assert problems(with_group("git", "pull-request-labels", labels)) == []


def test_catalog_type_with_no_source_is_reported() -> None:
    entry = {**USERS, "handling": "evidence", "canonical": []}
    found = problems(with_group("graph", "users", entry))
    assert found == ["canonical type 'identity' has no source group and is not derived"]


def test_derived_type_is_not_reported_as_missing() -> None:
    coverage = with_group("graph", "users", {**USERS, "handling": "evidence", "canonical": []})
    coverage = {**coverage, "derived": {"identity": "computed by the identity engine"}}
    assert problems(coverage) == []


def test_type_both_derived_and_read_is_reported() -> None:
    coverage = {**COVERAGE, "derived": {"identity": "computed"}}
    assert problems(coverage) == [
        "canonical type 'identity' is both derived and read from graph/users"
    ]


def test_derived_name_must_be_a_catalog_type() -> None:
    coverage = {**COVERAGE, "derived": {"ghost": "computed"}}
    assert problems(coverage) == ["derived type 'ghost' is not in the catalog"]


def test_provider_or_version_mismatch_is_reported() -> None:
    assert problems({**COVERAGE, "api_version": "7.1"}) == [
        "coverage is for azure-devops 7.1 but the snapshot is azure-devops 7.2"
    ]


def test_problems_are_sorted() -> None:
    found = problems({**COVERAGE, "areas": {"git": {"repositories": REPOSITORIES}}})
    assert len(found) == 3
    assert found == sorted(found)


class TestGroupCoverageRules:
    def test_not_needed_needs_a_reason(self) -> None:
        with pytest.raises(ValidationError, match="reason"):
            GroupCoverage.model_validate({"handling": "not_needed", "access": "none"})

    def test_not_needed_has_no_domain_access_or_types(self) -> None:
        with pytest.raises(ValidationError, match="not_needed"):
            GroupCoverage.model_validate(
                {"handling": "not_needed", "access": "read", "reason": "service health"}
            )

    def test_not_needed_is_valid_with_reason_only(self) -> None:
        entry = GroupCoverage.model_validate(
            {"handling": "not_needed", "access": "none", "reason": "service health"}
        )
        assert entry.domain is None

    def test_migrated_groups_need_a_domain(self) -> None:
        with pytest.raises(ValidationError, match="domain"):
            GroupCoverage.model_validate({"handling": "gei", "access": "none"})

    def test_gap_needs_a_reason(self) -> None:
        with pytest.raises(ValidationError, match="reason"):
            GroupCoverage.model_validate({**LABELS, "reason": None})

    def test_only_entity_groups_name_canonical_types(self) -> None:
        with pytest.raises(ValidationError, match="entity"):
            GroupCoverage.model_validate({**LABELS, "canonical": ["repository"]})

    @pytest.mark.parametrize("handling", ["entity", "evidence"])
    def test_read_handlings_need_source_access(self, handling: str) -> None:
        with pytest.raises(ValidationError, match="access"):
            GroupCoverage.model_validate({"domain": "code", "handling": handling, "access": "none"})

    def test_canonical_names_are_sorted_and_unique(self) -> None:
        entry = GroupCoverage.model_validate(
            {**REPOSITORIES, "canonical": ["repository", "push_policy", "repository"]}
        )
        assert entry.canonical == ("push_policy", "repository")

    def test_unknown_fields_are_rejected(self) -> None:
        with pytest.raises(ValidationError, match="extra"):
            GroupCoverage.model_validate({**REPOSITORIES, "tools": ["ado.git.list_repos"]})


class TestSnapshotRules:
    def test_area_keys_are_slugs(self) -> None:
        bad = {**SNAPSHOT, "areas": {"Git Area": SNAPSHOT["areas"]["git"]}}
        with pytest.raises(ValidationError, match="pattern"):
            ApiSnapshot.model_validate(bad)

    def test_group_needs_operations(self) -> None:
        empty = {"title": "Git", "groups": {"refs": {"title": "Refs", "operations": []}}}
        with pytest.raises(ValidationError, match="operations"):
            ApiSnapshot.model_validate({**SNAPSHOT, "areas": {"git": empty}})

    def test_group_list_lists_area_and_group_pairs_in_order(self) -> None:
        snapshot = ApiSnapshot.model_validate(SNAPSHOT)
        assert snapshot.group_keys() == (
            ("git", "pull-request-labels"),
            ("git", "repositories"),
            ("graph", "users"),
        )
