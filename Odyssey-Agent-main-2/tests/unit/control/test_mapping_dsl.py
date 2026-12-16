from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from urmp_contracts.errors import ConfigError
from urmp_control.engines.mapping.dsl import (
    Call,
    Const,
    In,
    MapFile,
    MappingError,
    MapRule,
    PathRef,
    Template,
    compile_text,
    load_map_file,
    predicate,
)

pytestmark = pytest.mark.unit


def rule(**fields: Any) -> dict[str, Any]:
    return {"id": "policy#x", "match": {"kind": "a"}, "emit": {}, "lowering": "native", **fields}


def map_file(**fields: Any) -> dict[str, Any]:
    return {"from": "ado.policy.list_configurations", "to": "canonical", "signature": "s",
            "rules": [rule()], **fields}  # fmt: skip


class TestExpressions:
    def test_whole_path_is_a_reference(self) -> None:
        assert compile_text("$.value.count") == PathRef(("value", "count"))

    def test_call_with_paths_strings_and_numbers(self) -> None:
        node = compile_text("bits($.settings, 'allowSquash:squash', 3)")
        assert node == Call("bits", (PathRef(("settings",)), Const("allowSquash:squash"), Const(3)))

    def test_nested_call(self) -> None:
        node = compile_text("lookup('ids', pluck($.owners, 'id'))")
        assert isinstance(node, Call)
        assert node.args[1] == Call("pluck", (PathRef(("owners",)), Const("id")))

    def test_call_without_arguments_is_checked_for_arity(self) -> None:
        with pytest.raises(MappingError, match="takes 1 arguments, got 0"):
            compile_text("mib()")

    def test_membership_test(self) -> None:
        assert compile_text("'squash' in $.methods") == In(Const("squash"), PathRef(("methods",)))

    @pytest.mark.parametrize("text", ["user:$.id", "$.ref/*", "ado.policy:$.type_id"])
    def test_text_with_paths_is_a_template(self, text: str) -> None:
        node = compile_text(text)
        assert isinstance(node, Template)
        assert node.text == text

    @pytest.mark.parametrize(
        "text", ["pull_request", "refs/heads/main", "true", "3", "~default_branch", "a (b)"]
    )
    def test_anything_else_is_plain_text(self, text: str) -> None:
        assert compile_text(text) == Const(text)

    @pytest.mark.parametrize("text", ["$.a $.b", "mib($.a) $.b"])
    def test_expression_followed_by_more_is_a_template(self, text: str) -> None:
        assert isinstance(compile_text(text), Template)

    def test_unknown_function_is_rejected(self) -> None:
        with pytest.raises(MappingError, match="unknown function shell"):
            compile_text("shell($.x)")

    def test_too_many_arguments_is_rejected(self) -> None:
        with pytest.raises(MappingError, match="mib takes 1 arguments, got 2"):
            compile_text("mib($.a, $.b)")

    def test_unknown_function_inside_in_is_rejected(self) -> None:
        with pytest.raises(MappingError, match="unknown function nope"):
            compile_text("'a' in nope($.x)")

    def test_keywords_are_values_inside_calls(self) -> None:
        assert compile_text("first($.a, true, null)") == Call(
            "first", (PathRef(("a",)), Const(True), Const(None))
        )


class TestPredicates:
    def test_plain_value_is_equality(self) -> None:
        assert predicate("user") == ("eq", "user")

    def test_operator_mapping(self) -> None:
        assert predicate({"regex": "^a"}) == ("regex", "^a")

    def test_operator_with_other_keys_is_rejected(self) -> None:
        with pytest.raises(MappingError, match="a predicate is a value or one of"):
            predicate({"exists": True, "eq": 1})

    def test_other_mapping_is_rejected(self) -> None:
        with pytest.raises(MappingError, match="a predicate is a value or one of"):
            predicate({"kind": "a"})


class TestRule:
    def test_ending_rule_needs_a_lowering(self) -> None:
        with pytest.raises(ValidationError, match="needs a lowering"):
            MapRule.model_validate(rule(lowering=None))

    def test_continuing_rule_needs_no_lowering(self) -> None:
        assert MapRule.model_validate(rule(lowering=None, **{"continue": True})).continue_

    @pytest.mark.parametrize(
        ("match", "problem"),
        [
            ({"x": {"regex": "("}}, "does not compile"),
            ({"x": {"regex": 3}}, "must be a string"),
            ({"x": {"exists": "yes"}}, "must be true or false"),
            ({"x": {"empty": 1}}, "must be true or false"),
            ({"x": {"in": "a"}}, "must be a list"),
            ({"x": {"not_in": "a"}}, "must be a list"),
            ({"x": {"gt": "1"}}, "must be an integer"),
            ({"x": {"gt": True}}, "must be an integer"),
            ({"$x": 1}, "not a \\$. path"),
            ({"x": {"a": 1, "b": 2}}, "a predicate is a value"),
        ],
    )
    def test_bad_match_is_rejected(self, match: dict[str, Any], problem: str) -> None:
        with pytest.raises(ValidationError, match=problem):
            MapRule.model_validate(rule(match=match))

    def test_when_keys_are_context_paths(self) -> None:
        with pytest.raises(ValidationError, match="not a context path"):
            MapRule.model_validate(rule(when={"$.target.plan": "enterprise"}))

    def test_bad_expression_in_emit_is_rejected_at_load(self) -> None:
        with pytest.raises(ValidationError, match="unknown function"):
            MapRule.model_validate(rule(emit={"a": ["x", {"b": "nope($.y)"}]}))

    @pytest.mark.parametrize("field", ["requires", "notes"])
    def test_bad_expression_in_text_is_rejected_at_load(self, field: str) -> None:
        with pytest.raises(ValidationError, match="unknown function"):
            MapRule.model_validate(rule(**{field: ["nope($.y)"]}))

    def test_rule_id_names_its_family(self) -> None:
        with pytest.raises(ValidationError, match="id"):
            MapRule.model_validate(rule(id="min_reviewers"))

    def test_test_expecting_a_match_needs_emit(self) -> None:
        with pytest.raises(ValidationError, match="expects emit"):
            MapRule.model_validate(rule(tests=[{"input": {}}]))

    def test_test_expecting_no_match_has_no_emit(self) -> None:
        with pytest.raises(ValidationError, match="expects emit"):
            MapRule.model_validate(rule(tests=[{"input": {}, "matches": False, "emit": {}}]))


class TestMapFile:
    def test_valid_file_loads(self) -> None:
        assert MapFile.model_validate(map_file()).from_ == "ado.policy.list_configurations"

    def test_rule_ids_are_unique(self) -> None:
        with pytest.raises(ValidationError, match="used more than once: policy#x"):
            MapFile.model_validate(map_file(rules=[rule(), rule()]))

    def test_needs_a_rule(self) -> None:
        with pytest.raises(ValidationError, match="rules"):
            MapFile.model_validate(map_file(rules=[]))

    @pytest.mark.parametrize(
        "fields",
        [
            {"each": {"path": "$.scopes", "as": "call"}},
            {"join": {"call": {"table": "t", "key": "$.k"}}},
            {"each": {"path": "$.scopes", "as": "context"}},
            {
                "each": {"path": "$.scopes", "as": "repo"},
                "join": {"repo": {"table": "t", "key": "$.k"}},
            },
        ],
    )
    def test_bound_names_differ(self, fields: dict[str, Any]) -> None:
        with pytest.raises(ValidationError, match="must bind different names"):
            MapFile.model_validate(map_file(**fields))

    def test_signature_is_checked(self) -> None:
        with pytest.raises(ValidationError, match="unknown function"):
            MapFile.model_validate(map_file(signature="nope($.x)"))

    def test_unknown_target_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="to"):
            MapFile.model_validate(map_file(to="gitlab"))

    def test_load_reports_the_file(self, tmp_path: Path) -> None:
        path = tmp_path / "policy.map.yaml"
        path.write_text("from: x\nto: canonical\nsignature: s\nrules: []\n", encoding="utf-8")
        with pytest.raises(ConfigError, match=r"policy\.map\.yaml: .*rules"):
            load_map_file(path)

    def test_load_rejects_bad_yaml(self, tmp_path: Path) -> None:
        path = tmp_path / "policy.map.yaml"
        path.write_text("rules: [\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="not valid yaml"):
            load_map_file(path)
