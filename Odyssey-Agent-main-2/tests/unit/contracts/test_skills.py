import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from urmp_contracts.canonical.code import Repository
from urmp_contracts.cli import main
from urmp_contracts.errors import ConfigError
from urmp_contracts.skills import (
    ArgConstraint,
    ExtractMode,
    SkillFrontMatter,
    SkillTools,
    export_skill_schemas,
    load_skill,
    skill_output_schema,
)

pytestmark = pytest.mark.unit

BODY = """# Things

## What exists
Things.

## How to extract
Call the tool.

## Gotchas
None.

## Output contract
Records matching schema.json.
"""


def front(**fields: Any) -> dict[str, Any]:
    return {
        "entity": "code.repo",
        "provider": "azure-devops",
        "domain": "code",
        "version": "0.1.0",
        "extract_mode": "deterministic",
        "unreadable_policy": "checklist",
        "canonical": "repository",
        "schema": "schema.json",
        "tools": "tools.yaml",
        "extractor": "extract.yaml",
        "ids": {"scope": "$.project_id", "source_id": "$.id"},
        **fields,
    }


TOOLS = {"read": [{"name": "ado.git.list_repos"}], "execute": [], "bulk": []}
EXTRACT: dict[str, Any] = {
    "inputs": ["project"],
    "calls": [
        {
            "id": "repos",
            "tool": "ado.git.list_repos",
            "args": {"project": "$.project"},
            "rows": "$.items",
        }
    ],
    "records": {
        "from": "repos",
        "map": "ado__canonical/repo.map.yaml",
    },
}


def write_skill(
    root: Path,
    *,
    meta: dict[str, Any] | None = None,
    body: str = BODY,
    tools: Any = TOOLS,
    schema: Any = None,
    folder: Path | None = None,
    extract: Any = EXTRACT,
) -> Path:
    meta = front() if meta is None else meta
    domain, _, name = str(meta.get("entity", "code.repo")).partition(".")
    path = folder or root / "providers" / str(meta.get("provider")) / domain / name
    path.mkdir(parents=True, exist_ok=True)
    text = f"---\n{yaml.safe_dump(meta)}---\n{body}"
    (path / "SKILL.md").write_text(text, encoding="utf-8")
    if tools is not None:
        (path / "tools.yaml").write_text(yaml.safe_dump(tools), encoding="utf-8")
    if schema is None and meta.get("schema"):
        schema = skill_output_schema(SkillFrontMatter.model_validate(meta))
    if schema is not None:
        (path / "schema.json").write_text(json.dumps(schema), encoding="utf-8")
    if meta.get("extractor") and extract is not None:
        (path / str(meta["extractor"])).write_text(yaml.safe_dump(extract), encoding="utf-8")
    return path


class TestLoad:
    def test_loads_a_source_skill(self, tmp_path: Path) -> None:
        skill = load_skill(tmp_path, write_skill(tmp_path))
        assert skill.ref == "azure-devops/code.repo@0.1.0"
        assert skill.front_matter.extract_mode is ExtractMode.DETERMINISTIC
        assert skill.body.startswith("# Things")
        assert skill.tools is not None
        assert [t.name for t in skill.tools.read] == ["ado.git.list_repos"]

    def test_schema_is_generated_from_the_canonical_type(self, tmp_path: Path) -> None:
        schema: Any = load_skill(tmp_path, write_skill(tmp_path)).schema
        assert schema["$id"] == "urmp:skills/azure-devops/code.repo"
        assert schema["version"] == "0.1.0"
        assert schema["required"] == ["records"]
        records = schema["properties"]["records"]
        assert records["items"] == {"$ref": "#/$defs/Repository"}
        assert (
            schema["$defs"]["Repository"]["properties"]
            == (Repository.model_json_schema()["properties"])
        )

    def test_stale_schema_is_rejected(self, tmp_path: Path) -> None:
        schema = skill_output_schema(SkillFrontMatter.model_validate(front()))
        schema["required"] = []
        with pytest.raises(ConfigError, match=r"schema\.json is out of date"):
            load_skill(tmp_path, write_skill(tmp_path, schema=schema))

    def test_hand_written_schema_needs_its_id_and_version(self, tmp_path: Path) -> None:
        meta = front(canonical=None, extract_mode="bulk", extractor=None)
        schema = {"$id": "urmp:skills/azure-devops/code.repo", "version": "0.0.9", "type": "object"}
        with pytest.raises(ConfigError, match="version"):
            load_skill(tmp_path, write_skill(tmp_path, meta=meta, schema=schema))

    def test_hand_written_schema_must_be_an_object(self, tmp_path: Path) -> None:
        meta = front(canonical=None, extract_mode="bulk", extractor=None)
        schema = {"$id": "urmp:skills/azure-devops/code.repo", "version": "0.1.0", "type": "array"}
        with pytest.raises(ConfigError, match="object"):
            load_skill(tmp_path, write_skill(tmp_path, meta=meta, schema=schema))

    def test_hand_written_schema_with_a_wrong_id_is_rejected(self, tmp_path: Path) -> None:
        meta = front(canonical=None, extract_mode="bulk", extractor=None)
        schema = {"$id": "urmp:skills/x", "version": "0.1.0", "type": "object"}
        with pytest.raises(ConfigError, match=r"\$id"):
            load_skill(tmp_path, write_skill(tmp_path, meta=meta, schema=schema))

    def test_hand_written_schema_loads(self, tmp_path: Path) -> None:
        meta = front(canonical=None, extract_mode="bulk", extractor=None)
        schema = {"$id": "urmp:skills/azure-devops/code.repo", "version": "0.1.0", "type": "object"}
        assert (
            load_skill(tmp_path, write_skill(tmp_path, meta=meta, schema=schema)).schema == schema
        )

    def test_folder_must_match_provider_domain_and_entity(self, tmp_path: Path) -> None:
        wrong = tmp_path / "providers" / "azure-devops" / "code" / "repos"
        with pytest.raises(ConfigError, match="providers/azure-devops/code/repo"):
            load_skill(tmp_path, write_skill(tmp_path, folder=wrong))

    def test_missing_skill_file_is_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match=r"SKILL\.md"):
            load_skill(tmp_path, tmp_path / "providers" / "x" / "code" / "repo")

    @pytest.mark.parametrize(
        ("text", "problem"),
        [
            ("no\n---\nentity: code.repo\n---\nbody\n", "must open the file"),
            ("---\nentity: code.repo\n", "is not closed"),
            ("---\n- a\n---\nbody\n", "must be a mapping"),
        ],
        ids=["not-opened", "not-closed", "not-a-mapping"],
    )
    def test_front_matter_must_be_a_fenced_mapping(
        self, tmp_path: Path, text: str, problem: str
    ) -> None:
        folder = write_skill(tmp_path)
        (folder / "SKILL.md").write_text(text, encoding="utf-8")
        with pytest.raises(ConfigError, match=f"front matter {problem}"):
            load_skill(tmp_path, folder)

    def test_unknown_front_matter_field_is_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="owner"):
            load_skill(tmp_path, write_skill(tmp_path, meta=front(owner="me"), schema={}))

    def test_invalid_yaml_is_a_config_error(self, tmp_path: Path) -> None:
        folder = write_skill(tmp_path)
        (folder / "SKILL.md").write_text("---\nentity: [x\n---\nbody\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="yaml"):
            load_skill(tmp_path, folder)

    @pytest.mark.parametrize(
        "section", ["What exists", "How to extract", "Gotchas", "Output contract"]
    )
    def test_source_skill_needs_every_section(self, tmp_path: Path, section: str) -> None:
        body = BODY.replace(f"## {section}\n", "")
        with pytest.raises(ConfigError, match=section):
            load_skill(tmp_path, write_skill(tmp_path, body=body))

    def test_named_tools_file_must_exist(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match=r"tools\.yaml"):
            load_skill(tmp_path, write_skill(tmp_path, tools=None))

    def test_named_schema_file_must_exist(self, tmp_path: Path) -> None:
        folder = write_skill(tmp_path)
        (folder / "schema.json").unlink()
        with pytest.raises(ConfigError, match=r"schema\.json"):
            load_skill(tmp_path, folder)

    def test_schema_that_is_not_json_is_rejected(self, tmp_path: Path) -> None:
        folder = write_skill(tmp_path)
        (folder / "schema.json").write_text("{", encoding="utf-8")
        with pytest.raises(ConfigError, match="not valid JSON"):
            load_skill(tmp_path, folder)

    def test_tools_file_is_validated(self, tmp_path: Path) -> None:
        tools = {"read": [{"name": "ado.git.list_repos", "limits": {}}]}
        with pytest.raises(ConfigError, match=r"tools\.yaml.*limits"):
            load_skill(tmp_path, write_skill(tmp_path, tools=tools))

    def test_skill_without_tools_or_schema_loads(self, tmp_path: Path) -> None:
        meta = front(tools=None, schema=None, canonical=None, extract_mode="bulk", extractor=None)
        skill = load_skill(tmp_path, write_skill(tmp_path, meta=meta, tools=None))
        assert (skill.tools, skill.schema) == (None, {})

    def test_agentic_skill_needs_evals(self, tmp_path: Path) -> None:
        meta = front(extract_mode="agentic")
        with pytest.raises(ConfigError, match="evals"):
            load_skill(tmp_path, write_skill(tmp_path, meta=meta))

    def test_agentic_skill_with_an_empty_evals_folder_is_rejected(self, tmp_path: Path) -> None:
        folder = write_skill(tmp_path, meta=front(extract_mode="agentic"))
        (folder / "evals").mkdir()
        with pytest.raises(ConfigError, match="evals"):
            load_skill(tmp_path, folder)

    def test_agentic_skill_with_an_eval_loads(self, tmp_path: Path) -> None:
        meta = front(extract_mode="agentic", extractor=None)
        folder = write_evals(write_skill(tmp_path, meta=meta))
        assert load_skill(tmp_path, folder).front_matter.extract_mode is ExtractMode.AGENTIC


CASE: dict[str, Any] = {"id": "all-repos", "scope": {"project": "web"}, "expected": "all.json"}


def write_evals(
    folder: Path,
    cases: list[dict[str, Any]] | None = None,
    *,
    expected: dict[str, Any] | None = None,
    **fields: Any,
) -> Path:
    evals = folder / "evals"
    evals.mkdir(exist_ok=True)
    content = {"min_field_accuracy": 0.9, "cases": [CASE] if cases is None else cases, **fields}
    (evals / "evals.yaml").write_text(yaml.safe_dump(content), encoding="utf-8")
    for name, value in (
        expected if expected is not None else {"all.json": {"records": []}}
    ).items():
        text = value if isinstance(value, str) else json.dumps(value)
        (evals / name).write_text(text, encoding="utf-8")
    return folder


def evals_fail(tmp_path: Path, folder: Path, match: str) -> None:
    with pytest.raises(ConfigError, match=match):
        load_skill(tmp_path, folder)


class TestEvals:
    def test_eval_set_loads_its_cases_and_gate(self, tmp_path: Path) -> None:
        skill = load_skill(tmp_path, write_evals(write_skill(tmp_path)))
        assert skill.evals is not None
        assert skill.evals.min_field_accuracy == 0.9
        (case,) = skill.evals.cases
        assert (case.id, case.scope, case.expected) == ("all-repos", {"project": "web"}, "all.json")

    def test_skill_without_an_eval_folder_has_no_eval_set(self, tmp_path: Path) -> None:
        assert load_skill(tmp_path, write_skill(tmp_path)).evals is None

    def test_eval_folder_needs_its_cases_file(self, tmp_path: Path) -> None:
        folder = write_skill(tmp_path)
        (folder / "evals").mkdir()
        evals_fail(tmp_path, folder, r"evals/evals\.yaml not found")

    def test_expected_output_must_exist(self, tmp_path: Path) -> None:
        folder = write_evals(write_skill(tmp_path), expected={})
        evals_fail(tmp_path, folder, r"case all-repos: no file evals/all\.json")

    def test_expected_output_must_be_json(self, tmp_path: Path) -> None:
        folder = write_evals(write_skill(tmp_path), expected={"all.json": "{"})
        evals_fail(tmp_path, folder, r"evals/all\.json is not valid JSON")

    def test_expected_output_must_fit_the_output_contract(self, tmp_path: Path) -> None:
        bad = {"all.json": {"records": [{"name": 1}]}}
        folder = write_evals(write_skill(tmp_path), expected=bad)
        evals_fail(tmp_path, folder, r"evals/all\.json: records\.0")

    def test_file_no_case_uses_is_refused(self, tmp_path: Path) -> None:
        files: dict[str, Any] = {"all.json": {"records": []}, "old.json": {"records": []}}
        folder = write_evals(write_skill(tmp_path), expected=files)
        evals_fail(tmp_path, folder, r"no case uses old\.json")

    def test_case_ids_are_unique(self, tmp_path: Path) -> None:
        folder = write_evals(write_skill(tmp_path), [CASE, CASE])
        evals_fail(tmp_path, folder, "all-repos more than once")

    def test_scope_must_hold_every_extractor_input(self, tmp_path: Path) -> None:
        folder = write_evals(write_skill(tmp_path), [{**CASE, "scope": {"other": "x"}}])
        evals_fail(tmp_path, folder, "case all-repos scope lacks extractor inputs: project")

    @pytest.mark.parametrize("value", [-0.1, 1.5])
    def test_gate_is_a_fraction(self, tmp_path: Path, value: float) -> None:
        folder = write_evals(write_skill(tmp_path), min_field_accuracy=value)
        evals_fail(tmp_path, folder, "min_field_accuracy")

    def test_eval_set_needs_a_case(self, tmp_path: Path) -> None:
        folder = write_evals(write_skill(tmp_path), [], expected={})
        evals_fail(tmp_path, folder, "cases")

    def test_skill_without_a_canonical_output_cannot_have_evals(self, tmp_path: Path) -> None:
        meta = front(canonical=None, schema=None, ids=None, extract_mode="bulk", extractor=None)
        folder = write_evals(write_skill(tmp_path, meta=meta))
        evals_fail(tmp_path, folder, "eval cases need a canonical output")


def extract(**changes: Any) -> dict[str, Any]:
    return {**EXTRACT, **changes}


class TestExtractor:
    def test_extractor_is_loaded_with_the_skill(self, tmp_path: Path) -> None:
        skill = load_skill(tmp_path, write_skill(tmp_path))
        assert skill.extractor is not None
        assert skill.extractor.records.map == "ado__canonical/repo.map.yaml"
        assert skill.extractor.call("repos").args == {"project": "$.project"}

    def test_deterministic_skill_needs_an_extractor(self) -> None:
        with pytest.raises(ValidationError, match="deterministic skill needs an extractor"):
            SkillFrontMatter.model_validate(front(extractor=None))

    @pytest.mark.parametrize("field", ["canonical", "tools"])
    def test_extractor_needs_canonical_and_tools(self, field: str) -> None:
        meta = front(extract_mode="bulk", **{field: None})
        with pytest.raises(ValidationError, match="needs canonical and tools"):
            SkillFrontMatter.model_validate(meta)

    def test_source_skill_with_canonical_records_needs_ids(self) -> None:
        with pytest.raises(ValidationError, match="needs ids"):
            SkillFrontMatter.model_validate(front(ids=None))

    def test_extractor_file_must_exist(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match=r"extract\.yaml"):
            load_skill(tmp_path, write_skill(tmp_path, extract=None))

    def test_extractor_may_call_only_read_grants(self, tmp_path: Path) -> None:
        call = {"id": "repos", "tool": "ado.git.list_refs", "rows": "$.items"}
        folder = write_skill(tmp_path, extract=extract(calls=[call]))
        with pytest.raises(ConfigError, match=r"ado\.git\.list_refs is not a read grant"):
            load_skill(tmp_path, folder)

    @pytest.mark.parametrize(
        ("changes", "message"),
        [
            ({"calls": [EXTRACT["calls"][0], EXTRACT["calls"][0]]}, "used more than once: repos"),
            ({"tables": {"t": {"from": "wikis", "key": "$.id"}}}, "table t reads wikis"),
            ({"records": {**EXTRACT["records"], "from": "other"}}, "records reads other"),
            ({"records": {**EXTRACT["records"], "map": "canonical__github/x.map.yaml"}}, "map"),
            ({"calls": [{**EXTRACT["calls"][0], "rows": "items"}]}, "rows"),
        ],
        ids=["repeated-call", "table-source", "records-source", "target-map", "rows"],
    )
    def test_malformed_extractor_is_rejected(
        self, tmp_path: Path, changes: dict[str, Any], message: str
    ) -> None:
        folder = write_skill(tmp_path, extract=extract(**changes))
        with pytest.raises(ConfigError, match=message):
            load_skill(tmp_path, folder)


# An org-level entity, such as users, has no scope inputs (ADR-046).
def test_an_extractor_without_inputs_is_org_level(tmp_path: Path) -> None:
    calls = [{**c, "args": {}} for c in EXTRACT["calls"]]
    folder = write_skill(tmp_path, extract=extract(inputs=[], calls=calls))
    skill = load_skill(tmp_path, folder)
    assert skill.extractor is not None
    assert skill.extractor.inputs == ()


def target(**fields: Any) -> dict[str, Any]:
    return {
        "entity": "code.ruleset",
        "provider": "github",
        "domain": "code",
        "version": "0.4.0",
        "similarity": {
            "identity_key": ["target", "conditions.ref_name.include"],
            "ignore_fields": ["id", "node_id"],
            "normalize": [{"sort": "rules[*].type"}, {"default": {"rules[0].x": False}}],
            "equivalent_when": ["name differs but rules + conditions + bypass equal"],
            "managed_marker": "name startswith '[urmp] '",
        },
        **fields,
    }


ALWAYS: dict[str, Any] = {
    "key": "public-projects",
    "when": "always",
    "question": "Does the organization allow public projects?",
    "choices": ["on", "off"],
    "blocking": False,
}
UNREADABLE: dict[str, Any] = {
    "key": "inventory",
    "when": "unreadable",
    "question": "Export the inventory by hand.",
    "choices": ["exported", "not_applicable"],
    "blocking": True,
}


UNKNOWN: dict[str, Any] = {
    "kind": "status-producer",
    "where": {"$.rule.kind": "external_status"},
    "question": "Which service posts this status?",
}


# A skill for settings no API exposes: its questions are all it has (ADR-049).
def asking(*questions: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return {
        "entity": "governance.org-policies",
        "provider": "azure-devops",
        "domain": "governance",
        "version": "0.1.0",
        "checklist": list(questions),
        **fields,
    }


class TestFrontMatter:
    def test_target_skill_with_similarity_loads(self, tmp_path: Path) -> None:
        folder = write_skill(tmp_path, meta=target(), body="# Rulesets\n", tools=None)
        similarity = load_skill(tmp_path, folder).front_matter.similarity
        assert similarity is not None
        assert similarity.identity_key == ("target", "conditions.ref_name.include")

    # What a target skill lowers decides when the snapshot reads it (doc 10, 9.1; ADR-055).
    def test_a_target_skill_names_the_canonical_types_it_carries(self) -> None:
        matter = SkillFrontMatter.model_validate(target(carries=["push_policy", "policy"]))
        assert matter.carries == ("policy", "push_policy")

    def test_a_carried_type_must_be_in_the_catalog(self) -> None:
        with pytest.raises(ValueError, match="not a catalog entity"):
            SkillFrontMatter.model_validate(target(carries=["ruleset"]))

    def test_only_a_target_skill_carries_types(self) -> None:
        with pytest.raises(ValueError, match="only a target skill"):
            SkillFrontMatter.model_validate(front(carries=["repository"]))

    # Doc 10, 9.2's conflict options per entity type (ADR-056); the default never destroys.
    def test_a_target_skill_lists_its_conflict_options_with_one_default(self) -> None:
        options = [
            {
                "key": "rename_target",
                "text": "Rename the target repository.",
                "default": True,
                "effect": "create_renamed",
            },
            {
                "key": "delete_target",
                "text": "Delete it.",
                "needs_reason": True,
                "effect": "replace",
            },
        ]
        matter = SkillFrontMatter.model_validate(target(conflict_options=options))
        assert [o.key for o in matter.conflict_options] == ["rename_target", "delete_target"]
        assert matter.default_conflict_option() == "rename_target"

    def test_conflict_options_need_exactly_one_default(self) -> None:
        options = [
            {"key": "a", "text": "A.", "effect": "none"},
            {"key": "b", "text": "B.", "effect": "none"},
        ]
        with pytest.raises(ValueError, match="exactly one default"):
            SkillFrontMatter.model_validate(target(conflict_options=options))

    def test_the_default_conflict_option_never_needs_a_reason(self) -> None:
        options = [
            {
                "key": "delete_target",
                "text": "D.",
                "default": True,
                "needs_reason": True,
                "effect": "replace",
            }
        ]
        with pytest.raises(ValueError, match="needs no reason"):
            SkillFrontMatter.model_validate(target(conflict_options=options))

    # Doc 10, 10.1 (ADR-057): the operations an object needs on the target, by level.
    def test_a_target_skill_declares_its_operations_by_level(self) -> None:
        ops = {"level": 3, "follow": [{"kind": "set_properties", "level": 3,
                                       "when": "custom_properties"}],
               "rename": {"paths": ["name"], "suffix": "-ado"}}  # fmt: skip
        matter = SkillFrontMatter.model_validate(target(operations=ops))
        assert matter.operations is not None
        assert (matter.operations.level, matter.operations.follow[0].kind) == (3, "set_properties")

    def test_a_follow_up_operation_is_never_before_its_object(self) -> None:
        ops = {"level": 3, "follow": [{"kind": "grant_repos", "level": 2, "when": "repos"}]}
        with pytest.raises(ValueError, match="before the object"):
            SkillFrontMatter.model_validate(target(operations=ops))

    # Doc 10, 10.3 (ADR-059): the tool that runs each of its operations.
    def test_operations_name_the_tool_of_each_kind(self) -> None:
        ops = {"level": 5, "tools": {"create": "github.rulesets.put",
                                     "delete": "github.rulesets.delete"}}  # fmt: skip
        matter = SkillFrontMatter.model_validate(target(operations=ops))
        assert matter.operations is not None
        assert matter.operations.tools["delete"] == "github.rulesets.delete"

    def test_a_tool_names_a_known_operation(self) -> None:
        ops = {"level": 5, "tools": {"archive": "github.rulesets.put"}}
        with pytest.raises(ValueError, match="tools for unknown operations: archive"):
            SkillFrontMatter.model_validate(target(operations=ops))

    # Doc 10, 12.1 (ADR-067): what undoes a create before cutover is one of its operations.
    def test_a_create_is_undone_by_an_operation_with_a_tool(self) -> None:
        tools = {"create": "github.rulesets.put", "delete": "github.rulesets.delete"}
        ops = {"level": 5, "compensation": "delete", "tools": tools}
        matter = SkillFrontMatter.model_validate(target(operations=ops))
        assert matter.operations is not None
        assert matter.operations.compensation_tool() == "github.rulesets.delete"
        no_undo = SkillFrontMatter.model_validate(target(operations={"level": 2}))
        assert no_undo.operations is not None
        assert no_undo.operations.compensation_tool() is None

    def test_a_compensation_without_a_tool_is_refused(self) -> None:
        ops = {"level": 5, "compensation": "delete", "tools": {"create": "github.rulesets.put"}}
        with pytest.raises(ValueError, match="compensation delete has no tool"):
            SkillFrontMatter.model_validate(target(operations=ops))

    # Doc 10, 12.3 (ADR-070): a create variant, follow-ups that wait or run first, and source
    # options with one safe default.
    @pytest.mark.parametrize(
        ("ops", "problem"),
        [
            ({"level": 3, "variants": [{"when": "placeholder", "kind": "create_placeholder"}]},
             "variants without a tool: create_placeholder"),
            ({"level": 3, "follow": [{"kind": "disable", "level": 3, "after": ["push"]}],
              "tools": {"disable": "ado.git.set_disabled"}},
             "wait for unknown follow-ups: push"),
            ({"level": 3, "follow": [{"kind": "enable", "level": 4, "before": True}],
              "tools": {"enable": "ado.git.set_disabled"}},
             "enable runs before the object, so at its level"),
        ],
    )  # fmt: skip
    def test_operations_that_cannot_run_as_written_are_refused(
        self, ops: dict[str, Any], problem: str
    ) -> None:
        with pytest.raises(ValueError, match=problem):
            SkillFrontMatter.model_validate(target(operations=ops))

    @pytest.mark.parametrize(
        ("options", "problem"),
        [
            ([{"key": "a", "text": "A", "default": True},
              {"key": "b", "text": "B", "default": True}], "exactly one default"),
            ([{"key": "a", "text": "A", "default": True, "needs_reason": True},
              {"key": "b", "text": "B"}], "default source option cannot need a reason"),
            ([{"key": "a", "text": "A", "default": True}, {"key": "a", "text": "B"}],
             "keys repeat"),
        ],
    )  # fmt: skip
    def test_source_options_have_one_safe_default(
        self, options: list[dict[str, Any]], problem: str
    ) -> None:
        asked = {"when": "archived", "question": "is disabled.", "options": options}
        with pytest.raises(ValueError, match=problem):
            SkillFrontMatter.model_validate(target(source_options=asked))

    def test_a_level_is_one_of_l0_to_l11(self) -> None:
        with pytest.raises(ValueError, match="less than or equal to 11"):
            SkillFrontMatter.model_validate(target(operations={"level": 12}))

    def test_skill_needs_an_extract_mode_or_similarity(self) -> None:
        with pytest.raises(ValueError, match="extract_mode or similarity"):
            SkillFrontMatter.model_validate(target(similarity=None))

    def test_a_skill_of_checklist_questions_alone_loads(self) -> None:
        meta = asking(ALWAYS)
        assert SkillFrontMatter.model_validate(meta).checklist[0].key == "public-projects"

    def test_a_skill_of_questions_reads_nothing(self) -> None:
        with pytest.raises(ValueError, match="reads nothing"):
            SkillFrontMatter.model_validate(asking(ALWAYS, tools="tools.yaml"))

    def test_a_skill_of_questions_asks_always(self) -> None:
        with pytest.raises(ValueError, match="unreadable"):
            SkillFrontMatter.model_validate(asking(UNREADABLE))

    def test_question_keys_are_distinct(self) -> None:
        with pytest.raises(ValueError, match="distinct"):
            SkillFrontMatter.model_validate(asking(ALWAYS, ALWAYS))

    def test_a_source_skill_has_at_most_one_unreadable_question(self) -> None:
        second = {**UNREADABLE, "key": "other"}
        with pytest.raises(ValueError, match="one unreadable"):
            SkillFrontMatter.model_validate(front(checklist=[UNREADABLE, second]))

    def test_a_source_skill_may_ask_when_unreadable(self) -> None:
        meta = SkillFrontMatter.model_validate(front(checklist=[UNREADABLE]))
        assert meta.unreadable_question() == meta.checklist[0]

    # Doc 10, 7.4 (ADR-050).
    def test_a_skill_with_records_may_declare_unknowns(self) -> None:
        meta = SkillFrontMatter.model_validate(front(unknowns=[UNKNOWN]))
        assert meta.unknowns[0].kind == "status-producer"

    def test_unknowns_need_canonical_records(self) -> None:
        with pytest.raises(ValueError, match="unknowns"):
            SkillFrontMatter.model_validate(asking(ALWAYS, unknowns=[UNKNOWN]))

    def test_unknown_kinds_are_distinct(self) -> None:
        with pytest.raises(ValueError, match="distinct"):
            SkillFrontMatter.model_validate(front(unknowns=[UNKNOWN, UNKNOWN]))

    def test_extract_mode_needs_an_unreadable_policy(self) -> None:
        with pytest.raises(ValueError, match="unreadable_policy"):
            SkillFrontMatter.model_validate(front(unreadable_policy=None))

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("entity", "repo"),
            ("entity", "project.repo"),
            ("domain", "source-control"),
            ("version", "1.0"),
            ("parent", "Code.Project"),
            ("canonical", "repo"),
            ("schema", "../schema.json"),
            ("tools", "sub/tools.yaml"),
            ("extract_mode", "magic"),
        ],
    )
    def test_field_rules(self, field: str, value: str) -> None:
        with pytest.raises(ValueError, match=field):
            SkillFrontMatter.model_validate(front(**{field: value}))

    def test_canonical_needs_a_schema_file(self) -> None:
        with pytest.raises(ValueError, match="canonical"):
            SkillFrontMatter.model_validate(front(schema=None))

    @pytest.mark.parametrize("step", [{}, {"sort": "a", "default": {"b": 1}}])
    def test_normalize_step_has_exactly_one_action(self, step: dict[str, Any]) -> None:
        meta = target()
        meta["similarity"]["normalize"] = [step]
        with pytest.raises(ValueError, match="sort or default"):
            SkillFrontMatter.model_validate(meta)

    def test_similarity_needs_an_identity_key(self) -> None:
        meta = target()
        meta["similarity"]["identity_key"] = []
        with pytest.raises(ValueError, match="identity_key"):
            SkillFrontMatter.model_validate(meta)


class TestTools:
    def test_a_tool_is_granted_once(self) -> None:
        tools = {
            "read": [{"name": "ado.git.list_repos"}],
            "execute": [{"name": "ado.git.list_repos"}],
        }
        with pytest.raises(ValueError, match=r"ado\.git\.list_repos"):
            SkillTools.model_validate(tools)

    def test_read_grants_map_tools_to_their_constraints(self) -> None:
        tools = SkillTools.model_validate(
            {
                "read": [
                    {"name": "ado.git.list_repos"},
                    {
                        "name": "ado.security.query_acls",
                        "constraints": {"token": {"pattern": "^repoV2/.+$"}},
                    },
                ],
                "execute": [{"name": "github.repos.create"}],
            }
        )
        grants = tools.read_grants()
        assert set(grants) == {"ado.git.list_repos", "ado.security.query_acls"}
        assert grants["ado.git.list_repos"] == {}
        assert grants["ado.security.query_acls"]["token"].pattern == "^repoV2/.+$"

    def test_lists_default_to_empty(self) -> None:
        assert SkillTools.model_validate({}).read_grants() == {}


LIST_CASE: dict[str, Any] = {
    "tool": "ado.git.list_repos",
    "args": {"project": "project-a"},
    "responses": ["list_repos.json"],
    "output": "list_repos.output.json",
}


def with_fixtures(
    root: Path, cases: Any, files: tuple[str, ...] = ("list_repos.json", "list_repos.output.json")
) -> Path:
    folder = write_skill(root)
    (folder / "fixtures").mkdir()
    for name in files:
        (folder / "fixtures" / name).write_text("{}", encoding="utf-8")
    if cases is not None:
        (folder / "fixtures" / "cases.yaml").write_text(yaml.safe_dump(cases), encoding="utf-8")
    return folder


class TestFixtureCases:
    def test_cases_are_loaded(self, tmp_path: Path) -> None:
        skill = load_skill(tmp_path, with_fixtures(tmp_path, [LIST_CASE]))
        [case] = skill.fixtures
        assert (case.tool, case.args, case.responses) == (
            "ado.git.list_repos",
            {"project": "project-a"},
            ("list_repos.json",),
        )

    def test_a_skill_without_fixtures_has_no_cases(self, tmp_path: Path) -> None:
        assert load_skill(tmp_path, write_skill(tmp_path)).fixtures == ()

    def test_an_expected_error_replaces_the_output(self, tmp_path: Path) -> None:
        case = {**LIST_CASE, "output": None, "error": "NOT_FOUND"}
        folder = with_fixtures(tmp_path, [case], files=("list_repos.json",))
        [loaded] = load_skill(tmp_path, folder).fixtures
        assert loaded.error == "NOT_FOUND"

    @pytest.mark.parametrize(
        "change",
        [{"error": "NOT_FOUND"}, {"output": None}],
        ids=["both", "neither"],
    )
    def test_a_case_expects_an_output_or_an_error(
        self, tmp_path: Path, change: dict[str, Any]
    ) -> None:
        with pytest.raises(ConfigError, match="exactly one of output or error"):
            load_skill(tmp_path, with_fixtures(tmp_path, [{**LIST_CASE, **change}]))

    def test_recordings_need_cases(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match=r"fixtures/cases\.yaml"):
            load_skill(tmp_path, with_fixtures(tmp_path, None))

    def test_a_named_file_must_exist(self, tmp_path: Path) -> None:
        folder = with_fixtures(tmp_path, [LIST_CASE], files=("list_repos.json",))
        with pytest.raises(ConfigError, match=r"list_repos\.output\.json"):
            load_skill(tmp_path, folder)

    def test_every_recording_is_used_by_a_case(self, tmp_path: Path) -> None:
        files = ("list_repos.json", "list_repos.output.json", "unused.json")
        with pytest.raises(ConfigError, match=r"unused\.json"):
            load_skill(tmp_path, with_fixtures(tmp_path, [LIST_CASE], files=files))

    def test_case_tool_must_be_granted_by_the_skill(self, tmp_path: Path) -> None:
        case = {**LIST_CASE, "tool": "ado.git.list_refs"}
        with pytest.raises(ConfigError, match=r"ado\.git\.list_refs is not granted"):
            load_skill(tmp_path, with_fixtures(tmp_path, [case]))

    @pytest.mark.parametrize("name", ["../list_repos.json", "sub/list_repos.json", "a.yaml"])
    def test_files_are_plain_json_names_in_the_folder(self, tmp_path: Path, name: str) -> None:
        with pytest.raises(ConfigError, match="responses"):
            load_skill(tmp_path, with_fixtures(tmp_path, [{**LIST_CASE, "responses": [name]}]))

    def test_cases_must_be_a_list(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="list of cases"):
            load_skill(tmp_path, with_fixtures(tmp_path, LIST_CASE))


class TestArgConstraint:
    def test_enum_allows_only_its_values(self) -> None:
        rule = ArgConstraint(enum=("2e9eb7ed-3c0a-47d4-87c1-0ffdd275fd87",))
        assert rule.allows("2e9eb7ed-3c0a-47d4-87c1-0ffdd275fd87")
        assert not rule.allows("52d39943-cb85-4d7f-8fa8-c6baac873819")
        assert not rule.allows(None)

    def test_pattern_matches_whole_strings_only(self) -> None:
        rule = ArgConstraint(pattern=r"^repoV2/[0-9a-f-]{36}$")
        assert rule.allows("repoV2/" + "a" * 36)
        assert not rule.allows("repoV2/" + "a" * 36 + "/extra")
        assert not rule.allows(7)

    def test_enum_and_pattern_both_apply(self) -> None:
        rule = ArgConstraint(enum=("main", "dev"), pattern=r"^m.*$")
        assert rule.allows("main")
        assert not rule.allows("dev")

    def test_non_string_enum_values_compare_exactly(self) -> None:
        rule = ArgConstraint(enum=(True,))
        assert rule.allows(True)
        assert not rule.allows(1)
        assert not rule.allows("true")

    def test_needs_enum_or_pattern(self) -> None:
        with pytest.raises(ValueError, match="enum or pattern"):
            ArgConstraint()

    @pytest.mark.parametrize("pattern", ["repoV2/.*", "^repoV2/.*", "repoV2/.*$"])
    def test_pattern_must_be_anchored(self, pattern: str) -> None:
        with pytest.raises(ValueError, match="anchored"):
            ArgConstraint(pattern=pattern)

    def test_pattern_must_compile(self) -> None:
        with pytest.raises(ValueError, match="pattern"):
            ArgConstraint(pattern="^([a-z$")

    def test_enum_cannot_be_empty(self) -> None:
        with pytest.raises(ValueError, match="enum"):
            ArgConstraint(enum=())


class TestExportSchemas:
    def test_writes_generated_schemas(self, tmp_path: Path) -> None:
        folder = write_skill(tmp_path)
        (folder / "schema.json").unlink()
        assert export_skill_schemas(tmp_path, check=False) == []
        assert load_skill(tmp_path, folder).schema["$id"] == "urmp:skills/azure-devops/code.repo"

    def test_check_reports_a_stale_schema_without_writing(self, tmp_path: Path) -> None:
        folder = write_skill(tmp_path)
        (folder / "schema.json").write_text("{}", encoding="utf-8")
        problems = export_skill_schemas(tmp_path, check=True)
        assert problems == ["providers/azure-devops/code/repo/schema.json is out of date"]
        assert (folder / "schema.json").read_text(encoding="utf-8") == "{}"

    def test_check_passes_when_current(self, tmp_path: Path) -> None:
        write_skill(tmp_path)
        assert export_skill_schemas(tmp_path, check=True) == []

    def test_hand_written_schemas_are_left_alone(self, tmp_path: Path) -> None:
        meta = front(canonical=None, extract_mode="bulk", extractor=None)
        schema = {"$id": "urmp:skills/azure-devops/code.repo", "version": "0.1.0", "type": "object"}
        folder = write_skill(tmp_path, meta=meta, schema=schema)
        assert export_skill_schemas(tmp_path, check=False) == []
        assert json.loads((folder / "schema.json").read_text(encoding="utf-8")) == schema

    def test_written_schema_ends_with_a_newline(self, tmp_path: Path) -> None:
        folder = write_skill(tmp_path)
        (folder / "schema.json").unlink()
        export_skill_schemas(tmp_path, check=False)
        assert (folder / "schema.json").read_text(encoding="utf-8").endswith("}\n")


def test_cli_checks_the_skill_schemas(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    folder = write_skill(tmp_path)
    (folder / "schema.json").write_text("{}", encoding="utf-8")
    assert main(["export-skill-schemas", "--skills", str(tmp_path), "--check"]) == 1
    assert "out of date" in capsys.readouterr().err
    assert main(["export-skill-schemas", "--skills", str(tmp_path)]) == 0
    assert main(["export-skill-schemas", "--skills", str(tmp_path), "--check"]) == 0


def test_check_reports_a_schema_that_is_not_json(tmp_path: Path) -> None:
    folder = write_skill(tmp_path)
    (folder / "schema.json").write_text("{", encoding="utf-8")
    assert export_skill_schemas(tmp_path, check=True) == [
        "providers/azure-devops/code/repo/schema.json is out of date"
    ]


# Volume limits and the modes a skill supports (doc 10, 7.1; ADR-044).
VOLUME: dict[str, Any] = {
    "probe": {"tool": "ado.git.list_repos", "args": {"project": "$.project"}, "count": "$.items"},
    "agentic_max": 25,
    "inline_max": 80,
}
BULK_EXTRACT: dict[str, Any] = {
    **EXTRACT,
    "calls": [{**EXTRACT["calls"][0], "bulk": "bulk.code.repos.snapshot"}],
}


class TestVolumeAndModes:
    def test_a_skill_reads_its_volume_limits(self, tmp_path: Path) -> None:
        skill = load_skill(tmp_path, write_skill(tmp_path, meta=front(volume=VOLUME)))
        volume = skill.front_matter.volume
        assert volume is not None
        assert (volume.probe.tool, volume.agentic_max, volume.inline_max) == (
            "ado.git.list_repos", 25, 80,
        )  # fmt: skip

    def test_the_agentic_limit_cannot_pass_the_inline_limit(self) -> None:
        with pytest.raises(ValidationError, match="agentic_max"):
            SkillFrontMatter.model_validate(front(volume={**VOLUME, "agentic_max": 81}))

    def test_volume_limits_need_an_extractor(self) -> None:
        with pytest.raises(ValidationError, match="extractor"):
            SkillFrontMatter.model_validate(front(volume=VOLUME, extractor=None))

    def test_an_extractor_supports_the_declared_and_deterministic_modes(
        self, tmp_path: Path
    ) -> None:
        skill = load_skill(tmp_path, write_skill(tmp_path))
        assert skill.modes() == {ExtractMode.DETERMINISTIC}

    def test_a_call_naming_a_bulk_tool_adds_the_bulk_mode(self, tmp_path: Path) -> None:
        skill = load_skill(tmp_path, write_skill(tmp_path, extract=BULK_EXTRACT))
        assert skill.modes() == {ExtractMode.DETERMINISTIC, ExtractMode.BULK}
        assert skill.extractor is not None
        assert skill.extractor.calls[0].bulk == "bulk.code.repos.snapshot"

    def test_declaring_bulk_without_a_bulk_call_supports_no_bulk(self, tmp_path: Path) -> None:
        meta = front(canonical=None, extract_mode="bulk", extractor=None)
        schema = {"$id": "urmp:skills/azure-devops/code.repo", "version": "0.1.0", "type": "object"}
        skill = load_skill(tmp_path, write_skill(tmp_path, meta=meta, schema=schema))
        assert skill.modes() == frozenset()

    def test_declaring_bulk_with_a_bulk_call_supports_it(self, tmp_path: Path) -> None:
        path = write_skill(tmp_path, meta=front(extract_mode="bulk"), extract=BULK_EXTRACT)
        assert load_skill(tmp_path, path).modes() == {ExtractMode.DETERMINISTIC, ExtractMode.BULK}
