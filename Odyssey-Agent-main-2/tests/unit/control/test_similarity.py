from typing import Any

import pytest
from urmp_contracts.skills import Similarity
from urmp_control.engines.similarity import (
    equivalence,
    fingerprint,
    is_managed,
    normalized,
    target_key,
)

pytestmark = pytest.mark.unit

# A target skill's similarity spec (doc 10, 9.1; ADR-055): which fields are the object's key,
# which are noise, and how lists are ordered before two objects are compared.
RULESET = Similarity.model_validate(
    {
        "identity_key": ["repository", "target", "conditions.ref_name.include"],
        "ignore_fields": ["id", "links.self"],
        "normalize": [{"sort": "rules[*].type"}, {"default": {"rules[0].parameters": None}}],
    }
)


def ruleset(**changes: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": 7,
        "name": "[urmp] main-protection",
        "repository": "drift-test",
        "target": "branch",
        "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
        "rules": [{"type": "pull_request", "parameters": {"n": 1}}, {"type": "deletion"}],
        "links": {"self": "https://example.invalid/1", "html": "h"},
    }
    return {**base, **changes}


def test_ignored_fields_are_dropped_where_their_path_points() -> None:
    found = normalized(ruleset(), RULESET)
    assert "id" not in found
    assert found["links"] == {"html": "h"}


def test_a_list_is_sorted_by_the_named_field() -> None:
    assert [r["type"] for r in normalized(ruleset(), RULESET)["rules"]] == [
        "deletion",
        "pull_request",
    ]


def test_a_default_fills_only_a_missing_field() -> None:
    rules = normalized(ruleset(), RULESET)["rules"]
    assert rules[0] == {"type": "deletion", "parameters": None}
    assert rules[1]["parameters"] == {"n": 1}


def test_a_list_of_values_sorts_by_value() -> None:
    spec = Similarity.model_validate(
        {"identity_key": ["property_name"], "normalize": [{"sort": "allowed_values"}]}
    )
    item = {"property_name": "p", "allowed_values": ["b", "a"]}
    assert normalized(item, spec)["allowed_values"] == ["a", "b"]


def test_noise_and_order_do_not_change_the_fingerprint() -> None:
    reordered = ruleset(id=8, rules=list(reversed(ruleset()["rules"])))
    assert fingerprint(reordered, RULESET) == fingerprint(ruleset(), RULESET)


def test_a_changed_rule_changes_the_fingerprint() -> None:
    edited = ruleset(rules=[{"type": "pull_request", "parameters": {"n": 2}}, {"type": "deletion"}])
    assert fingerprint(edited, RULESET) != fingerprint(ruleset(), RULESET)


def test_the_key_holds_the_identity_fields_in_order() -> None:
    assert target_key(ruleset(), RULESET) == '["drift-test","branch",["~DEFAULT_BRANCH"]]'


def test_a_missing_key_field_is_null() -> None:
    assert target_key(ruleset(repository=None), RULESET).startswith("[null,")


def test_normalizing_leaves_the_item_unchanged() -> None:
    item = ruleset()
    normalized(item, RULESET)
    assert item == ruleset()


def test_a_default_never_replaces_a_value_that_is_set() -> None:
    item = ruleset(rules=[{"type": "deletion", "parameters": {"kept": True}}])
    assert normalized(item, RULESET)["rules"][0]["parameters"] == {"kept": True}


# Doc 10, 9.2 (ADR-056): when two different objects still count as the same, and which found
# objects are the platform's own.
PROPERTY = Similarity.model_validate(
    {
        "identity_key": ["property_name"],
        "normalize": [{"sort": "allowed_values"}],
        "equivalent": [{"kind": "superset", "path": "allowed_values"}],
    }
)
WANTED = {"property_name": "ado_project", "allowed_values": ["Checkout", "Payments"]}


def test_a_superset_of_values_is_equivalent_and_names_the_extra() -> None:
    found = {**WANTED, "allowed_values": ["Payments", "Data", "Checkout"]}
    assert equivalence(WANTED, found, PROPERTY) == ["allowed_values: superset (extra: Data)"]


def test_a_missing_value_is_not_equivalent() -> None:
    found = {**WANTED, "allowed_values": ["Payments", "Data"]}
    assert equivalence(WANTED, found, PROPERTY) is None


def test_another_difference_is_not_equivalent() -> None:
    found = {**WANTED, "allowed_values": ["Checkout", "Payments", "Data"], "required": True}
    assert equivalence(WANTED, found, PROPERTY) is None


def test_extra_keys_in_a_mapping_are_equivalent() -> None:
    spec = Similarity.model_validate(
        {"identity_key": ["name"], "equivalent": [{"kind": "extra_keys", "path": "properties"}]}
    )
    wanted = {"name": "a", "properties": {"ado_project": "Payments"}}
    found = {"name": "a", "properties": {"ado_project": "Payments", "team": "x"}}
    assert equivalence(wanted, found, spec) == ["properties: extra keys (team)"]


def test_a_name_differing_only_in_case_is_equivalent() -> None:
    spec = Similarity.model_validate(
        {"identity_key": ["slug"], "equivalent": [{"kind": "case_insensitive", "path": "name"}]}
    )
    assert equivalence(
        {"slug": "a", "name": "Payments"}, {"slug": "a", "name": "payments"}, spec
    ) == ["name: differs only in case"]


def test_the_managed_marker_is_a_prefix_or_a_value() -> None:
    by_prefix = Similarity.model_validate(
        {"identity_key": ["name"], "managed": {"path": "name", "prefix": "[urmp] "}}
    )
    assert is_managed({"name": "[urmp] main"}, by_prefix)
    assert not is_managed({"name": "main"}, by_prefix)
    assert not is_managed({"name": "main"}, RULESET)


def test_a_key_with_another_value_is_not_an_extra_key() -> None:
    spec = Similarity.model_validate(
        {"identity_key": ["name"], "equivalent": [{"kind": "extra_keys", "path": "properties"}]}
    )
    wanted = {"name": "a", "properties": {"ado_project": "Payments"}}
    found = {"name": "a", "properties": {"ado_project": "Other", "team": "x"}}
    assert equivalence(wanted, found, spec) is None
