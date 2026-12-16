from typing import Any

import pytest
from canonical_examples import eid
from pydantic import ValidationError
from urmp_contracts.canonical.code import PolicyIR, PushPolicyIR
from urmp_contracts.canonical.entity import SourceRef
from urmp_control.engines.mapping.dsl import DslLowering, MapFile, MappingError, MapRule
from urmp_control.engines.mapping.engine import (
    MapContext,
    MapResult,
    Outcome,
    apply_mapping_rules,
    canonical_entity,
    github_fragment,
    index_rows,
    matches,
    render,
    run_rule_tests,
)

pytestmark = pytest.mark.unit

CTX = MapContext("0.1.0", {"target": {"plan": "team"}}, {"repos": {"r1": {"name": "api"}}})
SOURCE = SourceRef(provider="ado", ref="policy/1", skill="azure-devops/code.repo@0.1.0")


def rule(rule_id: str, **fields: Any) -> dict[str, Any]:
    return {"id": f"t#{rule_id}", "lowering": "native", **fields}


def mapping(*rules: dict[str, Any], **fields: Any) -> MapFile:
    return MapFile.model_validate(
        {"from": "tool.x", "to": "canonical", "signature": "sig:$.kind", "rules": rules, **fields}
    )


def one(map_file: MapFile, item: dict[str, Any], ctx: MapContext = CTX) -> MapResult:
    [result] = apply_mapping_rules(map_file, item, ctx)
    return result


def check(match: Any, value: Any, **when: Any) -> bool:
    parsed = MapRule.model_validate(rule("m", match={"$.v": match}, when=when))
    return matches(parsed, {"v": value}, CTX.values)


class TestMatch:
    @pytest.mark.parametrize(
        ("match", "value", "result"),
        [
            ("a", "a", True),
            ("a", "b", False),
            (True, 1, False),
            (1, True, False),
            ([1], [1], True),
            ({"in": ["a", "b"]}, "b", True),
            ({"in": [1]}, True, False),
            ({"not_in": ["a", "b"]}, "c", True),
            ({"not_in": ["a", "b"]}, "a", False),
            ({"not_in": [1]}, True, True),
            ({"regex": "(?i)^exact$"}, "Exact", True),
            ({"regex": "^x"}, 3, False),
            ({"exists": True}, 0, True),
            ({"exists": True}, None, False),
            ({"exists": False}, None, True),
            ({"empty": True}, [], True),
            ({"empty": True}, None, True),
            ({"empty": False}, ["a"], True),
            ({"empty": False}, "", False),
            ({"contains": "semi"}, ["semi", "merge"], True),
            ({"contains": "semi"}, "semi", False),
            ({"contains": {"type": "a"}}, [{"type": "a", "n": 1}], True),
            ({"contains": {"type": "a"}}, [{"type": "b"}, "a"], False),
            ({"contains": {"type": True}}, [{"type": 1}], False),
            ({"gt": 1}, 2, True),
            ({"gt": 1}, 1, False),
            ({"gt": 0}, True, False),
            ({"gt": 0}, "5", False),
        ],
    )
    def test_operators(self, match: Any, value: Any, result: bool) -> None:
        assert check(match, value) is result

    def test_bare_key_is_a_top_level_field(self) -> None:
        parsed = MapRule.model_validate(rule("m", match={"kind": "a"}))
        assert matches(parsed, {"kind": "a"}, {})

    def test_missing_path_is_null(self) -> None:
        assert check({"exists": False}, None)
        parsed = MapRule.model_validate(rule("m", match={"$.a.b.c": {"exists": False}}))
        assert matches(parsed, {"a": "text"}, {})

    def test_when_reads_the_run_context(self) -> None:
        assert check({"exists": True}, 1, **{"target.plan": "team"})
        assert not check({"exists": True}, 1, **{"target.plan": "enterprise"})

    def test_missing_context_never_equals(self) -> None:
        assert not check({"exists": True}, 1, **{"decision.d1": "yes"})


class TestRender:
    def test_paths_keep_their_type(self) -> None:
        assert render({"n": "$.count"}, {"count": 2}, {}) == {"n": 2}

    def test_missing_paths_leave_the_key_out(self) -> None:
        assert render({"n": "$.count", "m": "x"}, {}, {}) == {"m": "x"}

    def test_lists_and_nesting(self) -> None:
        assert render({"a": [{"b": "$.x"}, "lit"]}, {"x": 1}, {}) == {"a": [{"b": 1}, "lit"]}

    def test_template_fills_text(self) -> None:
        assert render("user:$.id/$.n", {"id": "a1", "n": 3}, {}) == "user:a1/3"

    @pytest.mark.parametrize("value", [None, True, ["x"], {"a": 1}])
    def test_template_needs_text_values(self, value: Any) -> None:
        with pytest.raises(MappingError, match=r"\$\.id has no text value"):
            render("user:$.id", {"id": value}, {})

    def test_template_replaces_each_reference_once(self) -> None:
        assert render("$.a-$.a", {"a": "x"}, {}) == "x-x"

    def test_in_tests_list_membership_strictly(self) -> None:
        assert render("'squash' in $.m", {"m": ["squash"]}, {}) is True
        assert render("1 in $.m", {"m": [True]}, {}) is False
        assert render("'a' in $.m", {}, {}) is False

    def test_in_tests_text_containment(self) -> None:
        assert render("'ab' in $.m", {"m": "cabd"}, {}) is True
        assert render("1 in $.m", {"m": "1"}, {}) is False

    def test_function_errors_name_the_function(self) -> None:
        with pytest.raises(MappingError, match=r"mib: .*whole number"):
            render("mib($.size)", {"size": 3}, {})

    def test_functions_see_the_tables(self) -> None:
        assert render("lookup('repos', $.r)", {"r": "r1"}, CTX.tables) == {"name": "api"}


class TestApply:
    def test_first_ending_rule_wins(self) -> None:
        result = one(mapping(rule("a", emit={"n": 1}), rule("b", emit={"n": 2})), {"kind": "k"})
        assert (result.outcome, result.emit, result.rules_applied) == (
            Outcome.MAPPED,
            {"n": 1},
            ("t#a@0.1.0",),
        )

    def test_continue_merges_emits(self) -> None:
        rules = (
            rule("a", emit={"scope": {"kind": "x"}, "tags": ["a"]}, **{"continue": True}),
            rule("b", emit={"scope": {"name": "$.kind"}, "tags": ["b"]}),
        )
        result = one(mapping(*rules), {"kind": "k"})
        assert result.emit == {"scope": {"kind": "x", "name": "k"}, "tags": ["a", "b"]}
        assert result.rules_applied == ("t#a@0.1.0", "t#b@0.1.0")

    def test_same_value_from_two_rules_is_fine(self) -> None:
        rules = (rule("a", emit={"n": 1}, **{"continue": True}), rule("b", emit={"n": 1}))
        assert one(mapping(*rules), {}).outcome is Outcome.MAPPED

    def test_conflicting_values_fail_and_name_the_key(self) -> None:
        rules = (
            rule("a", emit={"s": {"n": 1}}, **{"continue": True}),
            rule("b", emit={"s": {"n": 2}}),
        )
        result = one(mapping(*rules), {})
        assert result.outcome is Outcome.FAILED
        assert result.reason == "t#b: two rules set s.n to different values"

    def test_worst_lowering_wins(self) -> None:
        rules = (
            rule("a", lowering="gap", **{"continue": True}),
            rule("b", lowering="emulated", **{"continue": True}),
            rule("c"),
        )
        assert one(mapping(*rules), {}).lowering is DslLowering.GAP

    def test_lowering_order(self) -> None:
        rules = (rule("a", lowering="kept", **{"continue": True}), rule("b", lowering="emulated"))
        assert one(mapping(*rules), {}).lowering is DslLowering.KEPT

    def test_no_ending_rule_is_unmapped_with_a_signature(self) -> None:
        rules = (
            rule("a", lowering=None, emit={"s": 1}, **{"continue": True}),
            rule("b", match={"kind": "other"}),
        )
        result = one(mapping(*rules), {"kind": "k"})
        assert (result.outcome, result.source_signature, result.emit) == (
            Outcome.UNMAPPED,
            "sig:k",
            {"s": 1},
        )

    def test_explicit_unmapped_rule_is_unmapped(self) -> None:
        result = one(
            mapping(rule("a", lowering="unmapped", notes=["agent reads $.kind"])), {"kind": "k"}
        )
        assert (result.outcome, result.notes) == (Outcome.UNMAPPED, ("agent reads k",))

    def test_requires_and_notes_are_rendered(self) -> None:
        result = one(mapping(rule("a", requires=["link $.kind"], notes=["n"])), {"kind": "k"})
        assert (result.requires, result.notes) == (("link k",), ("n",))

    def test_render_error_fails_with_the_rule(self) -> None:
        result = one(mapping(rule("a", requires=["x:$.missing"])), {})
        assert result.outcome is Outcome.FAILED
        assert result.reason is not None
        assert result.reason.startswith("t#a: $.missing")

    def test_unreadable_signature_falls_back_to_its_text(self) -> None:
        assert one(mapping(rule("a")), {}).source_signature == "sig:$.kind"

    def test_call_arguments_are_bound(self) -> None:
        result = apply_mapping_rules(
            mapping(rule("a", emit={"p": "$.call.project"})), {}, CTX, {"project": "project-a"}
        )
        assert result[0].emit == {"p": "project-a"}

    def test_run_context_is_readable_as_context(self) -> None:
        [result] = apply_mapping_rules(
            mapping(rule("a", emit={"p": "$.context.target.plan"})), {}, CTX
        )
        assert result.emit == {"p": "team"}

    @pytest.mark.parametrize("name", ["call", "context"])
    def test_input_cannot_hide_a_bound_name(self, name: str) -> None:
        [result] = apply_mapping_rules(mapping(rule("a")), {name: 1}, CTX)
        assert (result.outcome, result.reason) == (
            Outcome.FAILED,
            f"the input already has {name}, which the map binds",
        )


class TestEachAndJoin:
    def fan_out(self) -> MapFile:
        return mapping(
            rule("a", emit={"repo": "$.repo.name", "ref": "$.scope.ref"}),
            each={"path": "$.settings.scope", "as": "scope"},
            join={"repo": {"table": "repos", "key": "$.scope.id"}},
        )

    def test_one_result_per_element_with_the_joined_row(self) -> None:
        item: dict[str, Any] = {
            "kind": "k",
            "settings": {"scope": [{"id": "r1", "ref": "main"}, {"id": None}]},
        }
        results = apply_mapping_rules(self.fan_out(), item, CTX)
        assert [r.emit for r in results] == [{"repo": "api", "ref": "main"}, {}]

    @pytest.mark.parametrize("scope", [None, [], "x"])
    def test_nothing_to_fan_out_fails(self, scope: Any) -> None:
        [result] = apply_mapping_rules(self.fan_out(), {"settings": {"scope": scope}}, CTX)
        assert (result.outcome, result.reason) == (
            Outcome.FAILED,
            "$.settings.scope has no elements to map",
        )

    def test_unknown_join_key_fails(self) -> None:
        item: dict[str, Any] = {"settings": {"scope": [{"id": "r9"}]}}
        [result] = apply_mapping_rules(self.fan_out(), item, CTX)
        assert result.reason == "repos has no entry for $.scope.id"

    def test_missing_join_table_fails(self) -> None:
        item: dict[str, Any] = {"settings": {"scope": [{"id": "r1"}]}}
        [result] = apply_mapping_rules(self.fan_out(), item, MapContext("0.1.0"))
        assert result.reason == "no repos table to join repo"

    def test_optional_join_without_an_entry_is_null(self) -> None:
        optional = mapping(
            rule("a", emit={"repo": "$.repo.name", "kind": "$.kind"}),
            join={"repo": {"table": "repos", "key": "$.id", "optional": True}},
        )
        [result] = apply_mapping_rules(optional, {"kind": "k", "id": "r9"}, CTX)
        assert result.emit == {"kind": "k"}

    def test_failure_keeps_the_signature(self) -> None:
        [result] = apply_mapping_rules(self.fan_out(), {"kind": "k"}, CTX)
        assert result.source_signature == "sig:k"


POLICY_EMIT: dict[str, Any] = {
    "entity": "policy",
    "scope": {"kind": "repository", "project": "project-a", "repository": "repo-a"},
    "ref_pattern": "refs/heads/main",
    "enforcement": "blocking",
    "rule": {"kind": "required_approvals", "count": 2},
}
ENTITY_ID = eid("project-a/repo-a", "policy", "1")


class TestIndexRows:
    def test_groups_rows_by_a_key(self) -> None:
        rows = [{"r": "1", "n": "a"}, {"r": "2", "n": "b"}, {"r": "1", "n": "c"}]
        assert index_rows(rows, "$.r") == {
            "1": [{"r": "1", "n": "a"}, {"r": "1", "n": "c"}],
            "2": [{"r": "2", "n": "b"}],
        }

    def test_unique_index_holds_one_row_per_key(self) -> None:
        assert index_rows([{"id": 7, "n": "a"}], "$.id", unique=True) == {"7": {"id": 7, "n": "a"}}

    def test_unique_index_refuses_a_repeated_key(self) -> None:
        with pytest.raises(MappingError, match="more than one row for 7"):
            index_rows([{"id": 7}, {"id": 7}], "$.id", unique=True)

    def test_rows_without_the_key_are_refused(self) -> None:
        with pytest.raises(MappingError, match=r"a row has no \$\.id"):
            index_rows([{"n": 1}], "$.id")


class TestOutputs:
    def result(self, emit: dict[str, Any], lowering: DslLowering = DslLowering.NATIVE) -> MapResult:
        return MapResult(Outcome.MAPPED, "sig", emit, lowering)

    def test_canonical_entity_adds_id_source_and_lowering(self) -> None:
        entity = canonical_entity(self.result(POLICY_EMIT), entity_id=ENTITY_ID, source=SOURCE)
        assert isinstance(entity, PolicyIR)
        assert (entity.id, entity.lowering) == (ENTITY_ID, "native")

    def test_push_policy_gets_its_lowering_too(self) -> None:
        emit = {**POLICY_EMIT, "entity": "push_policy", "max_file_size_bytes": 10}
        del emit["ref_pattern"], emit["rule"]
        entity = canonical_entity(
            self.result(emit, DslLowering.GAP), entity_id=ENTITY_ID, source=SOURCE
        )
        assert isinstance(entity, PushPolicyIR)
        assert entity.lowering == "gap"

    def test_invalid_output_is_a_mapping_error(self) -> None:
        emit = {**POLICY_EMIT, "rule": {"kind": "required_approvals", "count": 0}}
        with pytest.raises(MappingError, match=r"policy: .*count"):
            canonical_entity(self.result(emit), entity_id=ENTITY_ID, source=SOURCE)

    @pytest.mark.parametrize("name", [None, "nothing"])
    def test_output_must_name_a_catalog_entity(self, name: Any) -> None:
        with pytest.raises(MappingError, match="names no catalog entity"):
            canonical_entity(
                self.result({**POLICY_EMIT, "entity": name}), entity_id=ENTITY_ID, source=SOURCE
            )

    @pytest.mark.parametrize("outcome", [Outcome.UNMAPPED, Outcome.FAILED])
    def test_only_mapped_results_become_entities(self, outcome: Outcome) -> None:
        with pytest.raises(MappingError, match=f"sig is {outcome}, not mapped"):
            canonical_entity(
                MapResult(outcome, "sig", POLICY_EMIT), entity_id=ENTITY_ID, source=SOURCE
            )

    # A map may declare the canonical form of an input no rule maps (ADR-047): the result stays
    # UNMAPPED for the Mapping Agent, and becomes a record that says so.
    def test_an_unmapped_form_makes_an_unmapped_input_a_record(self) -> None:
        scope = {k: POLICY_EMIT[k] for k in ("scope", "ref_pattern", "enforcement")}
        unmapped = {
            "entity": "policy",
            "rule": {"kind": "unmapped", "source_signature": "$.signature"},
        }
        rules = (
            rule("where", lowering=None, emit=scope, **{"continue": True}),
            rule("known", match={"kind": "other"}),
        )
        result = one(mapping(*rules, unmapped=unmapped), {"kind": "k"})
        assert result.outcome is Outcome.UNMAPPED
        entity = canonical_entity(result, entity_id=ENTITY_ID, source=SOURCE)
        assert isinstance(entity, PolicyIR)
        assert entity.rule.model_dump() == {"kind": "unmapped", "source_signature": "sig:k"}
        assert entity.lowering is None

    def test_an_unmapped_form_that_does_not_compile_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="unknown function"):
            mapping(rule("a"), unmapped={"entity": "policy", "x": "nosuch($.kind)"})

    # A known type with no deterministic rule yet ends on lowering unmapped; its record still has
    # no lowering.
    def test_an_unmapped_rule_ending_gives_a_record_without_a_lowering(self) -> None:
        scope = {k: POLICY_EMIT[k] for k in ("scope", "ref_pattern", "enforcement")}
        unmapped = {
            "entity": "policy",
            "rule": {"kind": "unmapped", "source_signature": "$.signature"},
        }
        rules = (
            rule("where", lowering=None, emit=scope, **{"continue": True}),
            rule("known", lowering="unmapped"),
        )
        result = one(mapping(*rules, unmapped=unmapped), {"kind": "k"})
        assert result.lowering is DslLowering.UNMAPPED
        entity = canonical_entity(result, entity_id=ENTITY_ID, source=SOURCE)
        assert isinstance(entity, PolicyIR)
        assert entity.lowering is None

    def test_an_unmapped_form_is_not_used_for_a_mapped_input(self) -> None:
        unmapped = {
            "entity": "policy",
            "rule": {"kind": "unmapped", "source_signature": "$.signature"},
        }
        result = one(mapping(rule("a", emit=POLICY_EMIT), unmapped=unmapped), {"kind": "k"})
        assert result.emit == POLICY_EMIT

    def test_github_fragment_validates(self) -> None:
        emit = {"repo_settings": {"allow_squash_merge": True}}
        assert github_fragment(self.result(emit)).repo_settings is not None

    def test_invalid_github_fragment_is_a_mapping_error(self) -> None:
        with pytest.raises(MappingError, match=r"github fragment: .*needs rules"):
            github_fragment(self.result({}))


class TestRuleTests:
    def test_passing_tests_report_nothing(self) -> None:
        tests = [
            {"input": {"kind": "k"}, "emit": {"n": "k"}},
            {"input": {"kind": "z"}, "matches": False},
        ]
        assert (
            run_rule_tests(
                mapping(rule("a", match={"kind": "k"}, emit={"n": "$.kind"}, tests=tests)), "0.1.0"
            )
            == []
        )

    def test_wrong_emit_is_reported(self) -> None:
        tests = [{"input": {"kind": "k"}, "emit": {"n": "x"}}]
        problems = run_rule_tests(mapping(rule("a", emit={"n": "$.kind"}, tests=tests)), "0.1.0")
        assert problems == ["t#a test 1: emitted {'n': 'k'}, expected {'n': 'x'}"]

    def test_unexpected_match_is_reported(self) -> None:
        tests = [{"input": {"kind": "k"}, "matches": False}]
        assert run_rule_tests(mapping(rule("a", tests=tests)), "0.1.0") == [
            "t#a test 1: expected no match"
        ]

    def test_missing_match_is_reported(self) -> None:
        tests = [{"input": {"kind": "z"}, "emit": {}}]
        problems = run_rule_tests(mapping(rule("a", match={"kind": "k"}, tests=tests)), "0.1.0")
        assert problems == ["t#a test 1: expected a match"]

    def test_tests_use_their_context_and_tables(self) -> None:
        tests = [
            {
                "input": {"r": "r1"},
                "context": {"target": {"plan": "enterprise"}},
                "tables": {"repos": {"r1": "api"}},
                "emit": {"n": "api"},
            }
        ]
        r = rule(
            "a", when={"target.plan": "enterprise"}, emit={"n": "lookup('repos', $.r)"}, tests=tests
        )
        assert run_rule_tests(mapping(r), "0.1.0") == []

    def test_tests_read_their_context_as_context(self) -> None:
        tests = [{"input": {}, "context": {"target": {"plan": "free"}}, "emit": {"n": "free"}}]
        r = rule("a", emit={"n": "$.context.target.plan"}, tests=tests)
        assert run_rule_tests(mapping(r), "0.1.0") == []

    def test_render_errors_are_reported(self) -> None:
        tests = [{"input": {"size": 3}, "emit": {}}]
        problems = run_rule_tests(
            mapping(rule("a", emit={"n": "mib($.size)"}, tests=tests)), "0.1.0"
        )
        assert problems == ["t#a test 1: mib: 3 bytes is not a whole number of MiB"]
