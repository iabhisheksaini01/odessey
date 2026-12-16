import copy
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar

import pytest
from pydantic import ValidationError
from repo_layout import REPO_ROOT
from urmp_contracts.base import ContractModel
from urmp_contracts.canonical.catalog import CATALOG
from urmp_contracts.cli import main
from urmp_contracts.errors import ConfigError, SchemaIncompatibleError
from urmp_contracts.schemas import (
    SCHEMAS,
    VERSION_KEY,
    SchemaRef,
    build_registry,
    change_problem,
    check_schema_ref,
    export_schemas,
)

pytestmark = pytest.mark.unit

SCHEMAS_DIR = REPO_ROOT / "schemas"
SEMVER = r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$"


class Widget(ContractModel):
    schema_version: ClassVar[str] = "2.3.1"
    name: str


REGISTRY = build_registry([("test.widget", Widget)])


def walk(node: Any) -> list[Any]:
    found = [node]
    if isinstance(node, dict):
        for value in node.values():
            found += walk(value)
    elif isinstance(node, list):
        for value in node:
            found += walk(value)
    return found


class TestRegistry:
    def test_every_catalog_type_is_registered(self) -> None:
        assert {f"canonical.{name}" for name in CATALOG} <= set(SCHEMAS)

    @pytest.mark.parametrize("name", sorted(SCHEMAS))
    def test_model_declares_its_own_semver(self, name: str) -> None:
        model = SCHEMAS[name].model
        assert "schema_version" in vars(model), f"{model.__name__} inherits its schema_version"
        assert re.match(SEMVER, model.schema_version)

    def test_duplicate_names_are_rejected(self) -> None:
        with pytest.raises(ConfigError, match=r"test\.widget"):
            build_registry([("test.widget", Widget), ("test.widget", Widget)])

    def test_model_without_a_version_is_rejected(self) -> None:
        class Unversioned(ContractModel):
            name: str

        with pytest.raises(ConfigError, match="Unversioned"):
            build_registry([("test.unversioned", Unversioned)])


class TestGeneratedSchema:
    @pytest.mark.parametrize("name", sorted(SCHEMAS))
    def test_carries_id_dialect_and_version(self, name: str) -> None:
        schema = SCHEMAS[name].generate()
        assert schema["$id"] == f"urn:urmp:schema:{name}"
        assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        assert schema[VERSION_KEY] == SCHEMAS[name].version

    @pytest.mark.parametrize("name", sorted(SCHEMAS))
    def test_top_level_is_closed(self, name: str) -> None:
        assert SCHEMAS[name].generate()["additionalProperties"] is False

    # JSON Schema patterns are ECMA-262 regexes; (?P<name>...) is Python-only syntax.
    @pytest.mark.parametrize("name", sorted(SCHEMAS))
    def test_patterns_use_portable_regex_syntax(self, name: str) -> None:
        patterns = [
            n["pattern"]
            for n in walk(SCHEMAS[name].generate())
            if isinstance(n, dict) and "pattern" in n
        ]
        assert not [p for p in patterns if "(?P<" in p]


class TestCommittedSchemas:
    def test_committed_schemas_match_the_code(self) -> None:
        problems = export_schemas(SCHEMAS_DIR, check=True)
        assert problems == [], "\n".join(problems)


class TestExport:
    def test_writes_one_file_per_schema_then_checks_clean(self, tmp_path: Path) -> None:
        assert export_schemas(tmp_path, REGISTRY) == []
        assert [p.name for p in tmp_path.iterdir()] == ["test.widget.json"]
        assert export_schemas(tmp_path, REGISTRY, check=True) == []

    def test_check_reports_a_missing_file(self, tmp_path: Path) -> None:
        assert export_schemas(tmp_path, REGISTRY, check=True) == [
            "test.widget: missing or out of date; run urmp-contracts export-schemas"
        ]

    def test_check_reports_an_edited_file_without_fixing_it(self, tmp_path: Path) -> None:
        export_schemas(tmp_path, REGISTRY)
        path = tmp_path / "test.widget.json"
        path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        edited = path.read_text(encoding="utf-8")
        assert export_schemas(tmp_path, REGISTRY, check=True) != []
        assert path.read_text(encoding="utf-8") == edited

    def test_unregistered_file_is_reported(self, tmp_path: Path) -> None:
        export_schemas(tmp_path, REGISTRY)
        (tmp_path / "test.gone.json").write_text("{}\n", encoding="utf-8")
        assert export_schemas(tmp_path, REGISTRY) == [
            "test.gone.json: no model exports it; removing a schema is a breaking change, "
            "delete the file by hand"
        ]

    def test_change_without_a_version_bump_is_refused(self, tmp_path: Path) -> None:
        export_schemas(tmp_path, REGISTRY)
        path = tmp_path / "test.widget.json"
        committed = json.loads(path.read_text(encoding="utf-8"))
        committed["properties"]["name"]["type"] = "integer"
        path.write_text(json.dumps(committed), encoding="utf-8")
        problems = export_schemas(tmp_path, REGISTRY)
        assert problems == ["test.widget: schema changed; bump schema_version"]
        assert json.loads(path.read_text(encoding="utf-8")) == committed


def schema(**properties: Any) -> dict[str, Any]:
    return {
        "$id": "urn:urmp:schema:test.widget",
        VERSION_KEY: "1.2.0",
        "type": "object",
        "additionalProperties": False,
        "properties": properties or {"name": {"type": "string"}},
        "required": ["name"],
        "$defs": {"Kind": {"enum": ["a", "b"]}},
    }


def bumped(base: dict[str, Any], version: str) -> dict[str, Any]:
    return {**copy.deepcopy(base), VERSION_KEY: version}


class TestChangeRules:
    def test_unchanged_schema_is_fine(self) -> None:
        assert change_problem(schema(), schema()) is None

    def test_version_bump_alone_is_allowed_for_validator_changes(self) -> None:
        assert change_problem(schema(), bumped(schema(), "2.0.0")) is None

    def test_new_schema_has_no_previous_version(self) -> None:
        assert change_problem(None, schema()) is None

    def test_version_cannot_go_down(self) -> None:
        assert change_problem(schema(), bumped(schema(), "1.1.9")) == "schema_version went down"

    def test_optional_property_is_a_minor_change(self) -> None:
        new = bumped(schema(), "1.3.0")
        new["properties"]["note"] = {"type": "string"}
        assert change_problem(schema(), new) is None

    def test_new_definition_is_a_minor_change(self) -> None:
        new = bumped(schema(), "1.3.0")
        new["$defs"]["Extra"] = {"type": "string"}
        assert change_problem(schema(), new) is None

    def test_new_enum_value_is_a_minor_change(self) -> None:
        new = bumped(schema(), "1.3.0")
        new["$defs"]["Kind"]["enum"] = ["a", "b", "c"]
        assert change_problem(schema(), new) is None

    @pytest.mark.parametrize(
        "edit",
        [
            lambda s: s["properties"]["name"].update(default="widget"),
            lambda s: s["properties"]["name"].update(description="The widget's name."),
            lambda s: s.update(title="Widget"),
        ],
        ids=["default", "description", "title"],
    )
    def test_annotation_change_is_a_minor_change(
        self, edit: Callable[[dict[str, Any]], None]
    ) -> None:
        new = bumped(schema(), "1.3.0")
        edit(new)
        assert change_problem(schema(), new) is None
        assert change_problem(schema(), {**new, VERSION_KEY: "1.2.0"}) == (
            "schema changed; bump schema_version"
        )

    def test_property_named_like_an_annotation_still_counts(self) -> None:
        old = schema(name={"type": "string"}, default={"type": "string"})
        new = bumped(schema(name={"type": "string"}), "1.3.0")
        assert change_problem(old, new) == "breaking change; bump the major schema_version"

    @pytest.mark.parametrize(
        "edit",
        [
            lambda s: s.update(
                required=["name", "note"], properties={**s["properties"], "note": {}}
            ),
            lambda s: s.update(properties={}),
            lambda s: s["properties"]["name"].update(type="integer"),
            lambda s: s["properties"]["name"].update(maxLength=5),
            lambda s: s["$defs"]["Kind"].update(enum=["a"]),
            lambda s: s.update(additionalProperties=True),
        ],
        ids=["new-required", "removed", "retyped", "tightened", "enum-shrunk", "opened"],
    )
    def test_breaking_change_needs_a_major_bump(
        self, edit: Callable[[dict[str, Any]], None]
    ) -> None:
        new = bumped(schema(), "1.3.0")
        edit(new)
        assert change_problem(schema(), new) == "breaking change; bump the major schema_version"
        assert change_problem(schema(), {**new, VERSION_KEY: "2.0.0"}) is None

    def test_any_change_without_a_bump_is_refused(self) -> None:
        new = schema()
        new["properties"]["note"] = {"type": "string"}
        assert change_problem(schema(), new) == "schema changed; bump schema_version"


class TestSchemaRef:
    def test_parses_dollar_id_and_version(self) -> None:
        ref = SchemaRef.model_validate({"$id": "urn:urmp:schema:test.widget", "version": "2.1.0"})
        assert (ref.id, ref.version) == ("urn:urmp:schema:test.widget", "2.1.0")

    def test_version_must_be_semver(self) -> None:
        with pytest.raises(ValidationError, match="version"):
            SchemaRef.model_validate({"$id": "urn:urmp:schema:test.widget", "version": "2.1"})

    @pytest.mark.parametrize("version", ["2.3.1", "2.0.0", "2.3.0"])
    def test_same_major_at_or_below_the_runtime_is_accepted(self, version: str) -> None:
        ref = SchemaRef.model_validate({"$id": "urn:urmp:schema:test.widget", "version": version})
        assert check_schema_ref(ref, REGISTRY).model is Widget

    @pytest.mark.parametrize(
        ("version", "reason"),
        [("1.9.0", "major"), ("3.0.0", "major"), ("2.4.0", "newer"), ("2.3.2", "newer")],
    )
    def test_incompatible_version_is_rejected(self, version: str, reason: str) -> None:
        ref = SchemaRef.model_validate({"$id": "urn:urmp:schema:test.widget", "version": version})
        with pytest.raises(SchemaIncompatibleError, match=reason):
            check_schema_ref(ref, REGISTRY)

    def test_unknown_schema_is_rejected(self) -> None:
        ref = SchemaRef.model_validate({"$id": "urn:urmp:schema:test.gadget", "version": "1.0.0"})
        with pytest.raises(SchemaIncompatibleError, match="unknown"):
            check_schema_ref(ref, REGISTRY)


class TestCli:
    def test_export_then_check_succeeds(self, tmp_path: Path) -> None:
        assert main(["export-schemas", "--out", str(tmp_path)]) == 0
        assert main(["export-schemas", "--out", str(tmp_path), "--check"]) == 0
        assert len(list(tmp_path.glob("*.json"))) == len(SCHEMAS)

    def test_check_fails_and_reports_on_drift(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert main(["export-schemas", "--out", str(tmp_path), "--check"]) == 1
        assert "run urmp-contracts export-schemas" in capsys.readouterr().err
