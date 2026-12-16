import json
from pathlib import Path
from typing import Any, Literal

import pytest
import yaml
from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field, model_validator
from repo_layout import REPO_ROOT
from urmp_contracts.schemas import SCHEMAS

pytestmark = pytest.mark.unit

DOCS_DIR = REPO_ROOT / "tests" / "fixtures" / "docs"
RENDERED_DIR = DOCS_DIR / "rendered"


class Rendering(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_name: str = Field(alias="schema")
    file: str


class Entry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["validates", "pending", "not_a_contract"]
    renderings: list[Rendering] = []
    covered_by: str | None = None
    note: str | None = None

    @model_validator(mode="after")
    def _fields_match_status(self) -> "Entry":
        if (self.status == "validates") != bool(self.renderings):
            raise ValueError("validates entries, and only they, list renderings")
        if self.status == "validates" and not self.note:
            raise ValueError("validates entries note what changed from the doc")
        if (self.status == "pending") != bool(self.covered_by):
            raise ValueError("pending entries, and only they, name covered_by")
        if self.status == "not_a_contract" and not self.note:
            raise ValueError("not_a_contract entries need a note")
        return self


class Index(BaseModel):
    model_config = ConfigDict(extra="forbid")
    examples: dict[str, Entry]
    not_json: dict[str, str]


def load_index() -> Index:
    return Index.model_validate(yaml.safe_load((DOCS_DIR / "index.yaml").read_text("utf-8")))


def doc_examples() -> dict[str, Any]:
    found: dict[str, Any] = {}
    for path in sorted(DOCS_DIR.glob("doc*-examples.json")):
        examples = json.loads(path.read_text(encoding="utf-8"))
        assert not set(examples) & set(found), f"{path.name} repeats an example name"
        found.update(examples)
    return found


def renderings() -> list[tuple[str, Rendering]]:
    return [
        (name, rendering)
        for name, entry in load_index().examples.items()
        for rendering in entry.renderings
    ]


def records(path: Path) -> list[Any]:
    loaded = json.loads(path.read_text(encoding="utf-8"))
    return loaded if isinstance(loaded, list) else [loaded]


def test_every_doc_example_is_indexed() -> None:
    assert set(load_index().examples) == set(doc_examples())


def test_not_json_blocks_are_not_also_examples() -> None:
    index = load_index()
    assert not set(index.not_json) & set(index.examples)


def test_every_rendered_file_is_referenced() -> None:
    referenced = {rendering.file for _, rendering in renderings()}
    assert {p.name for p in RENDERED_DIR.glob("*.json")} == referenced


def test_no_doc_example_validates_as_written() -> None:
    examples = doc_examples()
    for name, rendering in renderings():
        schema = json.loads((REPO_ROOT / "schemas" / f"{rendering.schema_name}.json").read_text())
        assert not Draft202012Validator(schema).is_valid(examples[name]), (
            f"{name} now validates as written; drop its rendering and validate the doc example"
        )


@pytest.mark.parametrize(
    ("name", "rendering"), renderings(), ids=lambda v: v if isinstance(v, str) else v.file
)
def test_rendering_passes_the_committed_schema_and_round_trips(
    name: str, rendering: Rendering
) -> None:
    schema = json.loads((REPO_ROOT / "schemas" / f"{rendering.schema_name}.json").read_text())
    validator = Draft202012Validator(schema)
    model = SCHEMAS[rendering.schema_name].model
    for record in records(RENDERED_DIR / rendering.file):
        assert [e.message for e in validator.iter_errors(record)] == []
        parsed = model.model_validate(record)
        assert model.model_validate_json(parsed.model_dump_json(by_alias=True)) == parsed
