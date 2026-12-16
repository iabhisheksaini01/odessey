from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from urmp_contracts.api_coverage import ApiCoverage
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.domains import (
    DomainCatalog,
    OrgProposal,
    SkipProposal,
    catalog_problems,
    load_domain_catalog,
)
from urmp_contracts.errors import ConfigError

pytestmark = pytest.mark.unit

# The domain catalog and the Org Supervisor's proposal (doc 10, 7.2; ADR-045).


def catalog(**domains: dict[str, Any]) -> DomainCatalog:
    return DomainCatalog.model_validate({"provider": "azure-devops", "domains": domains})


IDENTITY: dict[str, Any] = {"order": 1, "entities": {"user": ["graph/users"]}}


class TestCatalog:
    def test_a_dependency_runs_in_an_earlier_order(self) -> None:
        access = {"order": 2, "depends_on": ["identity"], "entities": {"acl": ["security/acls"]}}
        assert catalog(identity=IDENTITY, access=access).entity_names() == {
            "identity.user",
            "access.acl",
        }

    def test_a_dependency_in_the_same_order_is_refused(self) -> None:
        access = {"order": 1, "depends_on": ["identity"], "entities": {"acl": ["security/acls"]}}
        with pytest.raises(ValidationError, match="must run earlier"):
            catalog(identity=IDENTITY, access=access)

    def test_a_dependency_that_is_not_listed_is_refused(self) -> None:
        access = {"order": 2, "depends_on": ["identity"], "entities": {"acl": ["security/acls"]}}
        with pytest.raises(ValidationError, match="not listed"):
            catalog(access=access)

    # Settings no API exposes, such as org policies, are answered by a human (ADR-049).
    def test_an_entity_no_api_reads_lists_no_group(self) -> None:
        entry = catalog(identity={"order": 1, "entities": {"user": []}}).domains[Domain.IDENTITY]
        assert entry.entities == {"user": ()}

    def test_a_domain_lists_at_least_one_entity(self) -> None:
        with pytest.raises(ValidationError):
            catalog(identity={"order": 1, "entities": {}})

    def test_a_missing_catalog_is_a_config_error(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="no domain catalog"):
            load_domain_catalog(tmp_path, "azure-devops")

    def test_a_catalog_that_breaks_the_rules_is_a_config_error(self, tmp_path: Path) -> None:
        path = tmp_path / "providers" / "azure-devops"
        path.mkdir(parents=True)
        (path / "domains.yaml").write_text("domains: {identity: {order: 0}}\n", "utf-8")
        with pytest.raises(ConfigError, match="domain catalog"):
            load_domain_catalog(tmp_path, "azure-devops")


def coverage(**groups: dict[str, Any]) -> ApiCoverage:
    areas: dict[str, dict[str, Any]] = {}
    for key, entry in groups.items():
        area, group = key.split("__")
        areas.setdefault(area, {})[group] = entry
    return ApiCoverage.model_validate(
        {"provider": "azure-devops", "api_version": "7.2", "derived": {}, "areas": areas}
    )


ENTITY = {"domain": "identity", "handling": "entity", "access": "read"}


class TestCatalogProblems:
    def test_a_catalog_that_reads_every_entity_group_has_none(self) -> None:
        assert catalog_problems(catalog(identity=IDENTITY), coverage(graph__users=ENTITY)) == []

    def test_an_entity_group_no_entity_reads_is_a_problem(self) -> None:
        both = coverage(graph__users=ENTITY, graph__groups=ENTITY)
        assert catalog_problems(catalog(identity=IDENTITY), both) == [
            "graph/groups is an entity group that no catalog entity reads"
        ]

    def test_a_source_that_is_not_classified_is_a_problem(self) -> None:
        assert catalog_problems(catalog(identity=IDENTITY), coverage(graph__groups=ENTITY)) == [
            "identity.user reads graph/users, which is not classified",
            "graph/groups is an entity group that no catalog entity reads",
        ]

    def test_a_source_in_another_domain_is_a_problem(self) -> None:
        other = {**ENTITY, "domain": "access"}
        assert catalog_problems(catalog(identity=IDENTITY), coverage(graph__users=other)) == [
            "identity.user reads graph/users, a access group"
        ]

    def test_a_gap_group_is_not_a_source(self) -> None:
        gap = {**ENTITY, "handling": "gap", "reason": "nothing carries it"}
        assert catalog_problems(catalog(identity=IDENTITY), coverage(graph__users=gap)) == [
            "identity.user reads graph/users, a gap group"
        ]


class TestOrgProposal:
    def test_a_skip_names_its_kind_and_target(self) -> None:
        skip = SkipProposal(target="entity:code.repo-policy", reason="r", evidence=("ledger:1",))
        assert (skip.kind, skip.name) == ("entity", "code.repo-policy")

    def test_a_skip_cites_evidence(self) -> None:
        with pytest.raises(ValidationError):
            SkipProposal(target="domain:quality", reason="r", evidence=())

    def test_a_skip_target_names_a_domain_or_entity(self) -> None:
        with pytest.raises(ValidationError):
            SkipProposal(target="project:alpha", reason="r", evidence=("ledger:1",))

    def test_each_domain_is_ordered_once(self) -> None:
        order = {"domain": "code", "order": 3, "reason": "r"}
        with pytest.raises(ValidationError, match="more than once"):
            OrgProposal.model_validate({"orders": [order, order], "summary": "s"})
