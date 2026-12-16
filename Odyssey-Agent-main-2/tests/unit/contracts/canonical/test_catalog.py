from typing import Any, get_args

import pytest
from canonical_examples import EXAMPLES
from pydantic import TypeAdapter, ValidationError
from urmp_contracts.canonical.catalog import (
    CANONICAL_TYPES,
    CATALOG,
    CanonicalRecord,
    build_catalog,
)
from urmp_contracts.canonical.code import Repository
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.errors import ConfigError

pytestmark = pytest.mark.unit

RECORD = TypeAdapter[Any](CanonicalRecord)

EXPECTED_DOMAINS = {
    "identity": Domain.IDENTITY,
    "group": Domain.IDENTITY,
    "membership": Domain.IDENTITY,
    "entitlement": Domain.IDENTITY,
    "access_control_entry": Domain.ACCESS,
    "effective_access": Domain.ACCESS,
    "access_grant": Domain.ACCESS,
    "bypass_grant": Domain.ACCESS,
    "project": Domain.PROJECT,
    "team": Domain.PROJECT,
    "team_settings": Domain.PROJECT,
    "area_node": Domain.PROJECT,
    "iteration": Domain.PROJECT,
    "repository": Domain.CODE,
    "ref_set": Domain.CODE,
    "pull_request_set": Domain.CODE,
    "policy": Domain.CODE,
    "push_policy": Domain.CODE,
    "repo_settings": Domain.CODE,
    "extension": Domain.GOVERNANCE,
    "advanced_security": Domain.GOVERNANCE,
    "audit_stream": Domain.GOVERNANCE,
    "notification_settings": Domain.GOVERNANCE,
    "personal_access_token": Domain.INTEGRATIONS,
    "service_hook": Domain.INTEGRATIONS,
    "github_connection": Domain.INTEGRATIONS,
    "wiki": Domain.KNOWLEDGE,
    "wiki_page": Domain.KNOWLEDGE,
    "process": Domain.WORK_TRACKING,
    "work_item_type": Domain.WORK_TRACKING,
    "behavior": Domain.WORK_TRACKING,
    "work_item_field": Domain.WORK_TRACKING,
    "picklist": Domain.WORK_TRACKING,
    "work_item_rule": Domain.WORK_TRACKING,
    "query": Domain.WORK_TRACKING,
    "tag": Domain.WORK_TRACKING,
    "work_item_template": Domain.WORK_TRACKING,
    "board": Domain.WORK_TRACKING,
    "delivery_plan": Domain.WORK_TRACKING,
}


def test_catalog_holds_the_first_slice_with_owner_domains() -> None:
    assert {name: model.domain for name, model in CATALOG.items()} == EXPECTED_DOMAINS


def test_every_catalog_type_has_an_example() -> None:
    assert set(EXAMPLES) == set(CATALOG)


def test_record_union_holds_exactly_the_catalog_types() -> None:
    union = get_args(get_args(CanonicalRecord)[0])
    assert set(union) == set(CANONICAL_TYPES)


@pytest.mark.parametrize("name", sorted(EXAMPLES))
def test_example_parses_to_its_type_through_the_record_union(name: str) -> None:
    record = RECORD.validate_python({**EXAMPLES[name], "entity": name})
    assert type(record) is CATALOG[name]


@pytest.mark.parametrize("name", sorted(EXAMPLES))
def test_round_trips_through_json(name: str) -> None:
    model = CATALOG[name]
    record = model.model_validate(EXAMPLES[name])
    assert model.model_validate_json(record.model_dump_json()) == record


@pytest.mark.parametrize("name", sorted(EXAMPLES))
def test_unknown_fields_are_rejected(name: str) -> None:
    with pytest.raises(ValidationError, match="extra"):
        CATALOG[name].model_validate({**EXAMPLES[name], "notes": "free text"})


@pytest.mark.parametrize("name", sorted(EXAMPLES))
def test_json_schema_is_closed(name: str) -> None:
    assert CATALOG[name].model_json_schema()["additionalProperties"] is False


@pytest.mark.parametrize("name", sorted(EXAMPLES))
def test_records_are_immutable(name: str) -> None:
    record = CATALOG[name].model_validate(EXAMPLES[name])
    with pytest.raises(ValidationError):
        record.id = "ent:x:y:z"  # type: ignore[misc]


@pytest.mark.parametrize("name", sorted(EXAMPLES))
def test_source_provenance_is_required(name: str) -> None:
    without_source = {k: v for k, v in EXAMPLES[name].items() if k != "source"}
    with pytest.raises(ValidationError, match="source"):
        CATALOG[name].model_validate(without_source)


def test_unknown_entity_name_is_rejected_by_the_record_union() -> None:
    with pytest.raises(ValidationError, match="entity"):
        RECORD.validate_python({**EXAMPLES["repository"], "entity": "pipeline"})


def test_build_catalog_rejects_duplicate_entity_names() -> None:
    with pytest.raises(ConfigError, match="repository"):
        build_catalog((Repository, Repository))
