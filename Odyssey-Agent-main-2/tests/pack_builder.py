import json
from pathlib import Path
from typing import Any

import yaml
from urmp_contracts.envelopes import Role
from urmp_contracts.prompts import AgentPrompt, parse_prompt
from urmp_contracts.skill_pack import ToolInfo
from urmp_contracts.skills import SkillFrontMatter, skill_output_schema

# Builds throwaway skill packs for loader, validator and index tests. Names are placeholders.

BODY = "# A skill\n\n## What exists\n\n## How to extract\n\n## Gotchas\n\n## Output contract\n"

TOOLS: dict[str, ToolInfo] = {
    "src.items.list": ToolInfo("src.items.list", Role.READ, frozenset({"scope", "kind"})),
    "src.items.get": ToolInfo("src.items.get", Role.READ, frozenset({"scope", "item"})),
    "src.items.write": ToolInfo("src.items.write", Role.EXECUTE, frozenset({"item"})),
    "src.items.copy": ToolInfo("src.items.copy", Role.BULK, frozenset({"item"})),
    "src.items.snapshot": ToolInfo("src.items.snapshot", Role.BULK, frozenset({"scope"})),
}


def write_pack(root: Path, version: str = "0.1.0") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    return root


def write_skill(
    root: Path,
    provider: str = "provider-a",
    domain: str = "code",
    name: str = "item",
    *,
    front: dict[str, Any] | None = None,
    tools: dict[str, Any] | None = None,
    fixtures: dict[str, Any] | None = None,
    cases: list[dict[str, Any]] | None = None,
    extract: dict[str, Any] | None = None,
) -> Path:
    folder = root / "providers" / provider / domain / name
    folder.mkdir(parents=True, exist_ok=True)
    meta: dict[str, Any] = {
        "entity": f"{domain}.{name}",
        "provider": provider,
        "domain": domain,
        "version": "0.1.0",
        # Bulk needs neither an extractor nor evals; tests that need those modes set them.
        "extract_mode": "bulk",
        "unreadable_policy": "checklist",
        "tools": "tools.yaml",
        **(front or {}),
    }
    meta = {key: value for key, value in meta.items() if value is not None}
    text = f"---\n{yaml.safe_dump(meta, sort_keys=False)}---\n{BODY}"
    (folder / "SKILL.md").write_text(text, encoding="utf-8")
    if meta.get("canonical"):
        schema = skill_output_schema(SkillFrontMatter.model_validate(meta))
        (folder / str(meta["schema"])).write_text(json.dumps(schema), encoding="utf-8")
    grants = tools if tools is not None else {"read": [{"name": "src.items.list"}]}
    (folder / "tools.yaml").write_text(yaml.safe_dump(grants), encoding="utf-8")
    if extract is not None:
        (folder / "extract.yaml").write_text(yaml.safe_dump(extract), encoding="utf-8")
    if fixtures is not None:
        (folder / "fixtures").mkdir(exist_ok=True)
        for file_name, content in fixtures.items():
            (folder / "fixtures" / file_name).write_text(json.dumps(content), encoding="utf-8")
    if cases is not None:
        (folder / "fixtures").mkdir(exist_ok=True)
        (folder / "fixtures" / "cases.yaml").write_text(yaml.safe_dump(cases), encoding="utf-8")
    return folder


EXTRACTOR_FRONT: dict[str, Any] = {
    "extract_mode": "deterministic",
    "canonical": "repository",
    "schema": "schema.json",
    "extractor": "extract.yaml",
    "ids": {"scope": "$.scope", "source_id": "$.id"},
}


def items_call(args: dict[str, Any]) -> dict[str, Any]:
    return {"id": "items", "tool": "src.items.list", "args": args, "rows": "$.items"}


def extractor(**changes: Any) -> dict[str, Any]:
    return {
        "inputs": ["scope"],
        "calls": [
            {
                "id": "items",
                "tool": "src.items.list",
                "args": {"scope": "$.scope"},
                "rows": "$.items",
            }
        ],
        "records": {
            "from": "items",
            "map": "src__canonical/item.map.yaml",
        },
        **changes,
    }


def write_map(root: Path, folder: str, name: str, content: dict[str, Any]) -> Path:
    path = root / "mappings" / folder / f"{name}.map.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(content, sort_keys=False), encoding="utf-8")
    return path


PROMPT_BODY = "You extract one entity type with read tools.\n"


def prompt_text(
    agent: str = "entity_agent",
    number: int = 1,
    *,
    front: dict[str, Any] | None = None,
    body: str = PROMPT_BODY,
) -> str:
    meta: dict[str, Any] = {
        "agent": agent,
        "version": f"{agent}@{number}",
        "model_aliases": ["fast"],
        "output_schema": "skill",
        "changelog": ["First version."],
        **(front or {}),
    }
    meta = {key: value for key, value in meta.items() if value is not None}
    return f"---\n{yaml.safe_dump(meta, sort_keys=False)}---\n{body}"


def write_prompt(
    root: Path,
    agent: str = "entity_agent",
    number: int = 1,
    *,
    front: dict[str, Any] | None = None,
    body: str = PROMPT_BODY,
) -> Path:
    path = root / "prompts" / agent / f"v{number}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(prompt_text(agent, number, front=front, body=body), encoding="utf-8")
    return path


def make_prompt(
    agent: str = "entity_agent", number: int = 1, *, body: str = PROMPT_BODY, **front: Any
) -> AgentPrompt:
    return parse_prompt(prompt_text(agent, number, front=front, body=body).encode(), "test")
