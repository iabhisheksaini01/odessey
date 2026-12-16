import json
import os
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from ado_replay import ORG, SERVICE, AdoReplay, Reply, ado_client
from github_replay import github_client
from jsonschema import Draft202012Validator
from record_ado_fixtures import leaks
from repo_layout import REPO_ROOT, SKILLS_DIR
from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import Role
from urmp_contracts.settings import load_settings
from urmp_contracts.skill_pack import build_skills_index, load_skill_pack
from urmp_contracts.skills import (
    SKILL_FILE,
    FixtureCase,
    Skill,
    export_skill_schemas,
    load_skill,
)
from urmp_control.engines.mapping.pack import validate_skill_pack
from urmp_gateway.errors import GatewayError
from urmp_gateway.registry import ToolContext, ToolRegistry
from urmp_gateway.toolboxes import GATEWAY_TOOLS as SERVED

pytestmark = pytest.mark.unit

SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


def test_skill_pack_version_is_semver() -> None:
    version = (SKILLS_DIR / "VERSION").read_text(encoding="utf-8").strip()
    assert SEMVER.match(version)


SKILL_FOLDERS = sorted(p.parent for p in SKILLS_DIR.glob(f"providers/*/*/*/{SKILL_FILE}"))
GATEWAY_TOOLS = {spec.name: spec for spec in SERVED}


def folder_id(folder: Path) -> str:
    return folder.relative_to(SKILLS_DIR).as_posix()


def test_pack_has_skills() -> None:
    assert SKILL_FOLDERS


@pytest.mark.parametrize("folder", SKILL_FOLDERS, ids=folder_id)
def test_skill_loads(folder: Path) -> None:
    load_skill(SKILLS_DIR, folder)


# A narrow form of the pack validation in doc 10, 3.3: the tools a skill grants exist in the
# gateway with the role the list implies, and constraints name real arguments.
@pytest.mark.parametrize("folder", SKILL_FOLDERS, ids=folder_id)
def test_skill_tools_exist_in_the_gateway(folder: Path) -> None:
    skill = load_skill(SKILLS_DIR, folder)
    tools = skill.tools
    # A skill of checklist questions alone reads nothing (ADR-049).
    if skill.front_matter.asks_only():
        assert tools is None
        return
    assert tools is not None
    for role, grants in ((Role.READ, tools.read), (Role.EXECUTE, tools.execute)):
        for grant in grants:
            spec = GATEWAY_TOOLS.get(grant.name)
            assert spec is not None, f"{grant.name} is not a gateway tool"
            assert spec.role is role
            assert set(grant.constraints) <= set(spec.input_model.model_fields)


@pytest.mark.parametrize("folder", SKILL_FOLDERS, ids=folder_id)
def test_skill_schema_is_valid_json_schema(folder: Path) -> None:
    Draft202012Validator.check_schema(dict(load_skill(SKILLS_DIR, folder).schema))


def test_generated_skill_schemas_are_current() -> None:
    assert export_skill_schemas(SKILLS_DIR, check=True) == []


PACK = load_skill_pack(SKILLS_DIR)
REGISTRY = ToolRegistry.from_specs(SERVED)
CASES = [
    (skill, number, case)
    for skill in PACK.skills.values()
    for number, case in enumerate(skill.fixtures, start=1)
]


def case_id(value: object) -> str:
    return value.ref if isinstance(value, Skill) else str(value)


def test_pack_validates_against_the_gateway() -> None:
    assert validate_skill_pack(PACK, REGISTRY.infos()) == []


def test_pack_has_fixture_cases() -> None:
    assert CASES


# Skill fixtures are recorded per skill (scripts/record_ado_fixtures.py --skill). Whatever wrote
# them, nothing in them may identify a person: every email is a placeholder.
@pytest.mark.parametrize(
    "fixture",
    sorted({skill.folder / "fixtures" / name for skill, _, case in CASES for name in case.files}),
    ids=lambda p: p.relative_to(SKILLS_DIR).as_posix(),
)
def test_skill_fixture_holds_no_real_email(fixture: Path) -> None:
    assert leaks(fixture.read_text("utf-8"), ()) == []


# Eval datasets are built from the same recordings and are held to the same rule.
@pytest.mark.parametrize(
    "file",
    sorted(p for skill in PACK.skills.values() for p in (skill.folder / "evals").glob("*")),
    ids=lambda p: p.relative_to(SKILLS_DIR).as_posix(),
)
def test_skill_eval_file_holds_no_real_email(file: Path) -> None:
    assert leaks(file.read_text("utf-8"), ()) == []


def recording(skill: Skill, name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((skill.folder / "fixtures" / name).read_text("utf-8"))
    return loaded


# Replay clients by the provider an endpoint class names. A case for a provider with no replay
# client fails, so it cannot pass by being skipped.
REPLAY_CLIENTS = {"ado": ado_client, "github": github_client}


async def replay_case(skill: Skill, case: FixtureCase) -> tuple[AdoReplay, ContractModel]:
    target = REGISTRY.get(case.tool)
    assert target is not None, f"{case.tool} is not a gateway tool"
    provider = target.endpoint_class.split(".")[0]
    assert provider in REPLAY_CLIENTS, f"no replay client for {provider}"
    records = [recording(skill, name) for name in case.responses]
    routes: dict[str, list[Reply]] = {}
    for record in records:
        response = httpx.Response(record["status"], json=record["body"], headers=record["headers"])
        routes.setdefault(record["request"]["path"], []).append(response)
    replay = AdoReplay(routes)
    ctx = ToolContext(
        caller=SERVICE,
        tool=target.name,
        endpoint_class=target.endpoint_class,
        clients={provider: REPLAY_CLIENTS[provider](replay)},
    )
    output = await target.fn(ctx, target.input_model.model_validate(case.args))
    return replay, output


# Every recording is requested, with the parameters it was recorded with.
def assert_replayed_as_recorded(skill: Skill, case: FixtureCase, replay: AdoReplay) -> None:
    recorded = {
        (r["request"]["path"], tuple(sorted(r["request"]["params"].items())))
        for r in (recording(skill, name) for name in case.responses)
    }
    sent = {
        (
            request.url.raw_path.decode().split("?")[0].removeprefix(f"/{ORG}"),
            tuple(sorted(dict(request.url.params).items())),
        )
        for request in replay.requests
    }
    assert sent == recorded


@pytest.mark.parametrize(("skill", "number", "case"), CASES, ids=case_id)
async def test_fixture_case_replays_to_its_expected_output(
    skill: Skill, number: int, case: FixtureCase
) -> None:
    if case.error is not None:
        with pytest.raises(GatewayError) as caught:
            await replay_case(skill, case)
        assert caught.value.code is case.error
        return
    assert case.output is not None
    replay, output = await replay_case(skill, case)
    assert_replayed_as_recorded(skill, case, replay)
    dumped = output.model_dump(mode="json", by_alias=True, serialize_as_any=True)
    # After a fixture refresh: URMP_WRITE_FIXTURE_OUTPUTS=1 rewrites the expected outputs from the
    # real tool, for review in the diff. It never passes a test on its own: the next run checks.
    if os.environ.get("URMP_WRITE_FIXTURE_OUTPUTS") == "1":
        text = json.dumps(dumped, indent=2, ensure_ascii=False) + "\n"
        (skill.folder / "fixtures" / case.output).write_text(text, encoding="utf-8")
        pytest.skip("expected output rewritten; review the diff and run again")
    assert dumped == recording(skill, case.output), f"case {number}"


def test_index_offers_every_skill_of_the_profile_providers() -> None:
    settings = load_settings(REPO_ROOT / "config" / "profiles" / "example.yaml", {})
    index = build_skills_index(
        PACK,
        source_provider=settings.source.provider,
        target_provider=settings.target.provider,
    )
    offered = {
        f"{side}/{domain}.{name}"
        for side, tree in (("source", index.source), ("target", index.target))
        for domain, names in tree.items()
        for name in names
    }
    expected = {
        f"{side}/{skill.front_matter.entity}"
        for skill in PACK.skills.values()
        for side, provider, kind in (
            ("source", settings.source.provider, skill.front_matter.extract_mode),
            ("target", settings.target.provider, skill.front_matter.similarity),
        )
        if skill.front_matter.provider == provider and kind is not None
    }
    assert offered == expected
    assert offered
