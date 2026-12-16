import unicodedata
from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError
from urmp_contracts.digest import canonical_json, sha256_digest
from urmp_contracts.errors import InvalidIdError
from urmp_contracts.ids import (
    EntityId,
    EntityIdParts,
    OperationId,
    make_entity_id,
    make_operation_id,
    parse_entity_id,
)

pytestmark = pytest.mark.unit

ENTITY_ID = TypeAdapter[str](EntityId)
OPERATION_ID = TypeAdapter[str](OperationId)

POLICY = {
    "tenant": "contoso-poc",
    "provider": "ado",
    "scope": "Payments/payments-api",
    "entity": "repo.policy",
    "source_id": "12",
}
RULESET = {
    "run_id": "run_0007",
    "target_entity": "gh:contoso-mig/payments-api:ruleset:main",
    "action": "create",
}


def entity_id(**overrides: str) -> str:
    return make_entity_id(**{**POLICY, **overrides})


def operation_id(**overrides: str) -> str:
    return make_operation_id(**{**RULESET, **overrides})


class TestCanonicalJson:
    def test_key_order_and_whitespace_do_not_matter(self) -> None:
        assert canonical_json({"b": 1, "a": [1, 2]}) == b'{"a":[1,2],"b":1}'

    def test_non_ascii_is_written_as_utf8(self) -> None:
        assert canonical_json(["é"]) == '["é"]'.encode()

    def test_nan_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="JSON"):
            canonical_json([float("nan")])

    def test_non_json_value_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="JSON"):
            canonical_json({"tags": {"a", "b"}})

    def test_digest_is_pinned(self) -> None:
        digest = sha256_digest(canonical_json({"b": None, "a": [1, "é"]}))
        assert digest == "sha256:1e02bc81a26af2f027329541e97eef36f3290bedc6dfe043dbe66b057ecb13ba"


class TestMakeEntityId:
    def test_plain_parts_read_as_written(self) -> None:
        assert entity_id() == "ent:contoso-poc:ado:Payments/payments-api:repo.policy:12"

    def test_same_inputs_give_the_same_id(self) -> None:
        assert entity_id() == entity_id()

    def test_result_matches_the_entity_id_type(self) -> None:
        assert ENTITY_ID.validate_python(entity_id(scope="Pay ments:x", source_id="a/b%")) != ""

    def test_colon_in_a_part_is_escaped(self) -> None:
        assert entity_id(scope="Pay:ments/payments-api") == (
            "ent:contoso-poc:ado:Pay%3Aments/payments-api:repo.policy:12"
        )

    def test_slash_in_source_id_is_escaped(self) -> None:
        assert entity_id(source_id="refs/heads/main").endswith(":refs%2Fheads%2Fmain")

    def test_case_is_preserved(self) -> None:
        assert entity_id(scope="payments/payments-api") != entity_id()

    def test_composed_and_decomposed_unicode_give_one_id(self) -> None:
        composed = unicodedata.normalize("NFC", "Café")
        decomposed = unicodedata.normalize("NFD", "Café")
        assert composed != decomposed
        assert entity_id(scope=composed) == entity_id(scope=decomposed)

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("tenant", "Contoso"),
            ("provider", "a:do"),
            ("entity", "Repo.Policy"),
            ("entity", "repo..policy"),
            ("scope", ""),
            ("scope", "Payments//payments-api"),
            ("scope", "/Payments"),
            ("source_id", ""),
        ],
    )
    def test_invalid_part_is_rejected_and_named(self, field: str, value: str) -> None:
        with pytest.raises(InvalidIdError, match=field):
            entity_id(**{field: value})

    def test_parts_are_keyword_only(self) -> None:
        with pytest.raises(TypeError):
            make_entity_id("contoso-poc", "ado", "Payments", "repo", "1")  # type: ignore[call-arg]


AWKWARD = [
    {},
    {"scope": "Pay:ments/payments api"},
    {"scope": "Payments\\Area 1/Team%20A"},
    {"source_id": "aad.ZjQ1==:x/y"},
    {"source_id": "%3A"},
    {"scope": "Zürich/Ünïcode", "source_id": "日本"},
]


class TestParseEntityId:
    @pytest.mark.parametrize("overrides", AWKWARD)
    def test_parse_inverts_make(self, overrides: dict[str, Any]) -> None:
        parts = {**POLICY, **overrides}
        assert parse_entity_id(make_entity_id(**parts)) == EntityIdParts(**parts)

    def test_escaped_text_and_its_raw_form_give_different_ids(self) -> None:
        assert entity_id(source_id="%3A") != entity_id(source_id=":")

    def test_distinct_awkward_inputs_give_distinct_ids(self) -> None:
        ids = {make_entity_id(**{**POLICY, **o}) for o in AWKWARD}
        assert len(ids) == len(AWKWARD)

    @pytest.mark.parametrize(
        "value",
        [
            "ent:contoso-poc:ado:Payments:repo",
            "ent:contoso-poc:ado:Pay ments:repo:1",
            "ent:contoso-poc:ado:Payments:repo:1:extra",
            "op:contoso-poc:ado:Payments:repo:1",
            "ent:contoso-poc:ado:Payments:repo:%zz",
            "ent:contoso-poc:ado:Payments:repo:%FF",
        ],
    )
    def test_malformed_ids_are_rejected(self, value: str) -> None:
        with pytest.raises(InvalidIdError, match="entity id"):
            parse_entity_id(value)

    def test_error_does_not_echo_the_value(self) -> None:
        with pytest.raises(InvalidIdError) as caught:
            parse_entity_id("ent:secret-looking:thing")
        assert "secret-looking" not in str(caught.value)


class TestEntityIdType:
    @pytest.mark.parametrize(
        "value",
        [
            "ent:contoso-poc:ado:Payments/payments-api:repo.policy:12",
            "ent:contoso-poc:ado:org:identity:aad.priya",
            "ent:contoso-poc:ado:Pay%3Aments:repo:refs%2Fheads%2Fmain",
        ],
    )
    def test_accepts_made_ids(self, value: str) -> None:
        assert ENTITY_ID.validate_python(value) == value

    @pytest.mark.parametrize(
        "value",
        [
            "ent:x:y:z",
            "ent:contoso-poc:ado:Pay ments:repo:1",
            "ent:contoso-poc:ado:Payments:repo:a:b",
            "ent:contoso-poc:ado:Payments:repo:%3a",
            "ent:Contoso:ado:Payments:repo:1",
        ],
    )
    def test_rejects_unescaped_or_short_ids(self, value: str) -> None:
        with pytest.raises(ValidationError, match="pattern"):
            ENTITY_ID.validate_python(value)


class TestMakeOperationId:
    def test_value_is_pinned(self) -> None:
        assert operation_id() == "op:run_0007:2e380f77672e9792"

    def test_same_inputs_give_the_same_id(self) -> None:
        assert operation_id() == operation_id()

    def test_result_matches_the_operation_id_type(self) -> None:
        assert OPERATION_ID.validate_python(operation_id()) == operation_id()

    @pytest.mark.parametrize(
        "overrides",
        [
            {"run_id": "run_0008"},
            {"target_entity": "gh:contoso-mig/payments-api:ruleset:release"},
            {"action": "update"},
        ],
    )
    def test_each_input_changes_the_id(self, overrides: dict[str, str]) -> None:
        assert operation_id(**overrides) != operation_id()

    def test_fields_cannot_bleed_into_each_other(self) -> None:
        assert operation_id(target_entity="ab", action="c") != operation_id(
            target_entity="a", action="bc"
        )

    def test_target_unicode_is_normalized(self) -> None:
        composed = unicodedata.normalize("NFC", "gh:contoso-mig/café:repo")
        decomposed = unicodedata.normalize("NFD", "gh:contoso-mig/café:repo")
        assert operation_id(target_entity=composed) == operation_id(target_entity=decomposed)

    @pytest.mark.parametrize(
        ("field", "value"),
        [("run_id", "0007"), ("target_entity", ""), ("action", "Create"), ("action", "")],
    )
    def test_invalid_input_is_rejected_and_named(self, field: str, value: str) -> None:
        with pytest.raises(InvalidIdError, match=field):
            operation_id(**{field: value})

    def test_short_legacy_form_is_rejected_by_the_type(self) -> None:
        with pytest.raises(ValidationError, match="pattern"):
            OPERATION_ID.validate_python("op:run_0007:7f3c2a19")
