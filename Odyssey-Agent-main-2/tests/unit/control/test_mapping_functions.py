import fnmatch
from typing import Any

import pytest
from urmp_control.engines.mapping.functions import (
    FUNCTIONS,
    FunctionError,
    any_of,
    bits,
    first,
    first_of,
    fnmatch_ref,
    glob_example,
    glob_to_codeowners,
    lookup,
    mib,
    nearest_color,
    only,
    other_than,
    path_of_length,
    pluck,
    plus,
)

pytestmark = pytest.mark.unit

TABLES: dict[str, dict[str, Any]] = {"identities": {"a1": {"kind": "identity"}, "7": "seven"}}


class TestLookup:
    def test_finds_a_row(self) -> None:
        assert lookup(TABLES, "identities", "a1") == {"kind": "identity"}

    def test_keys_are_compared_as_text(self) -> None:
        assert lookup(TABLES, "identities", 7) == "seven"

    def test_missing_key_is_null(self) -> None:
        assert lookup(TABLES, "identities", "zz") is None

    def test_null_key_is_null(self) -> None:
        assert lookup(TABLES, "identities", None) is None

    def test_list_of_keys(self) -> None:
        assert lookup(TABLES, "identities", ["7", "zz", None]) == ["seven", None, None]

    def test_null_keys_in_a_list_never_match(self) -> None:
        assert lookup({"t": {"None": "x"}}, "t", [None]) == [None]

    def test_unknown_table_is_an_error(self) -> None:
        with pytest.raises(FunctionError, match="no lookup table 'pipelines'"):
            lookup(TABLES, "pipelines", "1")


def test_first_skips_nulls() -> None:
    assert first({}, None, 0, 1) == 0


def test_first_of_nothing_is_null() -> None:
    assert first({}, None, None) is None


@pytest.mark.parametrize(
    ("values", "result"), [((False, None), False), ((None, True), True), ((1,), False)]
)
def test_any_of_counts_only_true(values: tuple[Any, ...], result: bool) -> None:
    assert any_of({}, *values) is result


class TestBits:
    def test_names_true_flags_in_argument_order(self) -> None:
        flags: dict[str, Any] = {
            "allowSquash": True,
            "allowRebase": True,
            "allowNoFastForward": False,
        }
        assert bits({}, flags, "allowRebase:rebase", "allowSquash:squash", "allowX:x") == [
            "rebase",
            "squash",
        ]

    def test_truthy_non_booleans_do_not_count(self) -> None:
        assert bits({}, {"a": 1, "b": "true"}, "a:a", "b:b") == []

    def test_a_name_appears_once(self) -> None:
        assert bits({}, {"a": True, "b": True}, "a:x", "b:x") == ["x"]

    def test_missing_flags_are_null(self) -> None:
        assert bits({}, None, "a:a") is None

    def test_flags_must_be_a_mapping(self) -> None:
        with pytest.raises(FunctionError, match="mapping of flags"):
            bits({}, [True], "a:a")

    @pytest.mark.parametrize("spec", ["a", "a:b:c", 3])
    def test_names_are_key_colon_name(self, spec: Any) -> None:
        with pytest.raises(FunctionError, match="'key:name'"):
            bits({}, {"a": True}, spec)


def test_only_keeps_allowed_values_in_order() -> None:
    assert only({}, ["semi_linear", "squash", "merge"], "merge", "squash") == ["squash", "merge"]


def test_only_of_null_is_null() -> None:
    assert only({}, None, "a") is None


def test_only_needs_a_list() -> None:
    with pytest.raises(FunctionError, match="must be a list"):
        only({}, "squash", "squash")


class TestPluck:
    def test_picks_a_field_from_each_row(self) -> None:
        assert pluck({}, [{"id": "a"}, {"id": "b"}, {}], "id") == ["a", "b", None]

    def test_null_rows_are_null(self) -> None:
        assert pluck({}, None, "id") is None

    def test_rows_must_be_mappings(self) -> None:
        with pytest.raises(FunctionError, match="list of mappings"):
            pluck({}, ["a"], "id")

    def test_field_must_be_a_name(self) -> None:
        with pytest.raises(FunctionError, match="field name"):
            pluck({}, [{"id": "a"}], 1)


class TestCodeowners:
    def test_one_line_per_path_with_every_owner(self) -> None:
        assert glob_to_codeowners({}, ["/src/Billing/*", "*.sql"], ["@lead", "@org/dba"]) == [
            "/src/Billing/* @lead @org/dba",
            "*.sql @lead @org/dba",
        ]

    def test_spaces_in_paths_are_escaped(self) -> None:
        assert glob_to_codeowners({}, ["/My Docs/*"], ["@a"]) == ["/My\\ Docs/* @a"]

    def test_exclusions_cannot_be_expressed(self) -> None:
        with pytest.raises(FunctionError, match="exclusion"):
            glob_to_codeowners({}, ["!/docs/*"], ["@a"])

    @pytest.mark.parametrize("owners", [[], [None], ["lead"]])
    def test_every_owner_needs_a_handle(self, owners: list[Any]) -> None:
        with pytest.raises(FunctionError, match="@handle"):
            glob_to_codeowners({}, ["*"], owners)

    def test_empty_path_is_rejected(self) -> None:
        with pytest.raises(FunctionError, match="non-empty"):
            glob_to_codeowners({}, [""], ["@a"])


@pytest.mark.parametrize(
    ("pattern", "github"),
    [
        ("refs/heads/main", "refs/heads/main"),
        ("refs/heads/release/*", "refs/heads/release/**/*"),
        ("~default_branch", "~DEFAULT_BRANCH"),
    ],
)
def test_fnmatch_ref(pattern: str, github: str) -> None:
    assert fnmatch_ref({}, pattern) == github


def test_fnmatch_ref_needs_text() -> None:
    with pytest.raises(FunctionError, match="ref pattern"):
        fnmatch_ref({}, None)


def test_mib_converts_whole_mebibytes() -> None:
    assert mib({}, 26_214_400) == 25


def test_mib_refuses_to_round() -> None:
    with pytest.raises(FunctionError, match="not a whole number of MiB"):
        mib({}, 26_214_401)


@pytest.mark.parametrize("size", [True, "25", None])
def test_mib_needs_an_integer(size: Any) -> None:
    with pytest.raises(FunctionError, match="size in bytes"):
        mib({}, size)


@pytest.mark.parametrize(
    ("name", "arity"), [("lookup", "2"), ("first", "at least 1"), ("bits", "at least 2")]
)
def test_arity_is_described(name: str, arity: str) -> None:
    assert FUNCTIONS[name].arity == arity


# Team and repository names on GitHub (doc 10, 9.2; ADR-056).
class TestNames:
    @pytest.mark.parametrize(
        ("text", "slug_text"),
        [("Payments-Leads", "payments-leads"),
         ("[Checkout]\\Release Admins", "checkout-release-admins"),
         ("  Platform  Team ", "platform-team"), ("DevOps", "devops")],
    )  # fmt: skip
    def test_slug_is_lowercase_words_joined_by_hyphens(self, text: str, slug_text: str) -> None:
        assert FUNCTIONS["slug"].fn({}, text) == slug_text

    def test_trim_prefix_removes_only_an_exact_prefix(self) -> None:
        assert FUNCTIONS["trim_prefix"].fn({}, "refs/heads/main", "refs/heads/") == "main"
        assert FUNCTIONS["trim_prefix"].fn({}, "refs/tags/v1", "refs/heads/") == "refs/tags/v1"
        assert FUNCTIONS["trim_prefix"].fn({}, None, "refs/heads/") is None

    def test_trim_suffix_removes_only_an_exact_suffix(self) -> None:
        assert FUNCTIONS["trim_suffix"].fn({}, "Payments Team", " Team") == "Payments"
        assert FUNCTIONS["trim_suffix"].fn({}, "Teamwork", " Team") == "Teamwork"

    @pytest.mark.parametrize(
        ("prefix", "text", "found"),
        [("Payments", "Payments", "payments"), ("Payments", "Payments-Leads", "payments-leads"),
         ("Payments", "Contributors", "payments-contributors"),
         (None, "Platform-Admins", "platform-admins"),
         ("Pay", "Payments", "pay-payments")],
    )  # fmt: skip
    def test_prefixed_names_a_slug_for_its_project_once(
        self, prefix: str | None, text: str, found: str
    ) -> None:
        assert FUNCTIONS["prefixed"].fn({}, prefix, text) == found

    def test_unless_equal_drops_a_value_equal_to_the_other(self) -> None:
        assert FUNCTIONS["unless_equal"].fn({}, "payments", "payments-leads") == "payments"
        assert FUNCTIONS["unless_equal"].fn({}, "payments", "payments") is None

    def test_a_name_with_no_letters_or_digits_is_refused(self) -> None:
        with pytest.raises(FunctionError, match="no letters or digits"):
            FUNCTIONS["slug"].fn({}, "---")


# Sandbox scenario inputs (doc 10, 11.3; ADR-065).
@pytest.mark.parametrize(
    ("glob", "path"),
    [
        ("**/CON", "urmp/CON"),
        ("**/COM[1-9]", "urmp/COM1"),
        ("*.exe", "x.exe"),
        ("src/**", "src/urmp/x"),
        ("a/[!x]b?", "a/zbx"),
        ("[!z]q", "yq"),
    ],
)
def test_glob_example_is_a_path_the_glob_matches(glob: str, path: str) -> None:
    assert glob_example({}, glob) == path
    assert fnmatch.fnmatch(path, glob.replace("**/", "*/").replace("**", "*"))


@pytest.mark.parametrize("length", [1, 50, 51, 52, 120, 401])
def test_path_of_length_has_exactly_that_length(length: int) -> None:
    path = path_of_length({}, length)
    assert isinstance(path, str)
    assert len(path) == length
    assert all(0 < len(part) <= 50 for part in path.split("/"))


def test_glob_example_of_a_list_uses_its_first_glob() -> None:
    assert glob_example({}, ["**/CON", "*.exe"]) == "urmp/CON"
    with pytest.raises(FunctionError):
        glob_example({}, [])


def test_plus_adds_whole_numbers_only() -> None:
    assert plus({}, 5, 1) == 6
    with pytest.raises(FunctionError):
        plus({}, True, 1)


def test_first_of_is_a_lists_first_item_or_nothing() -> None:
    assert first_of({}, ["squash", "rebase"]) == "squash"
    assert first_of({}, []) is None
    assert first_of({}, None) is None


def test_other_than_is_the_first_candidate_the_list_leaves_out() -> None:
    assert other_than({}, ["squash"], "merge", "squash", "rebase") == "merge"
    assert other_than({}, ["merge", "squash"], "merge", "squash", "rebase") == "rebase"
    assert other_than({}, ["merge", "squash", "rebase"], "merge", "squash", "rebase") is None
    assert other_than({}, None, "merge") is None


# Doc 10, 12.3 (ADR-069): an ADO color as the nearest of a target's named colors.
PALETTE = ("gray:6e7781", "blue:0969da", "green:1a7f37", "red:cf222e")


def test_nearest_color_names_the_closest_palette_color() -> None:
    assert nearest_color({}, "CC293D", *PALETTE) == "red"
    assert nearest_color({}, "#009CCC", *PALETTE) == "blue"
    assert nearest_color({}, "b2b2b2", *PALETTE) == "gray"


def test_nearest_color_of_nothing_is_nothing() -> None:
    assert nearest_color({}, None, *PALETTE) is None


@pytest.mark.parametrize("bad", [("zzzzzz", *PALETTE), ("CC293D", "red"), ("CC293D",)])
def test_nearest_color_needs_a_hex_color_and_named_entries(bad: tuple[str, ...]) -> None:
    with pytest.raises(FunctionError):
        nearest_color({}, *bad)
