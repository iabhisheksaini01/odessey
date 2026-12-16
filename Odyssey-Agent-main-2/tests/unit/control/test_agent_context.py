import json
from pathlib import Path
from typing import Any

import pytest
from pack_builder import make_prompt, write_pack, write_skill
from pydantic import ValidationError
from urmp_contracts.envelopes import Role, tool_allowlist_hash
from urmp_contracts.errors import ConfigError
from urmp_contracts.skill_pack import load_skill_pack
from urmp_contracts.skills import Skill
from urmp_contracts.unknowns import UnknownFinding
from urmp_control.agents.context import (
    ListedTool,
    agent_caller,
    compile_agent_context,
    compile_summary_context,
    model_tool_name,
)
from urmp_control.llm.gateway import SUBMIT_TOOL

pytestmark = pytest.mark.unit

PROMPT = make_prompt(body="You extract entities.\n")
CANONICAL = {
    "canonical": "repository",
    "schema": "schema.json",
    "ids": {"scope": "$.scope", "source_id": "$.id"},
}
READ_TOOLS = {
    "read": [{"name": "src.items.list"}, {"name": "src.items.get"}],
    "execute": [{"name": "src.items.write"}],
}
METADATA = ("$schema", "$id", "version")


def listed(name: str, *, read_only: bool = True) -> ListedTool:
    schema: dict[str, Any] = {"type": "object", "properties": {"scope": {"type": "string"}}}
    return ListedTool(
        name=name, description=f"About {name}.", input_schema=schema, read_only=read_only
    )


LISTED = (listed("src.items.get"), listed("src.items.list"))


def skill(tmp_path: Path, **front: Any) -> Skill:
    write_skill(write_pack(tmp_path), front={**CANONICAL, **front}, tools=READ_TOOLS)
    [loaded] = load_skill_pack(tmp_path).skills.values()
    return loaded


def compiled(tmp_path: Path, tools: tuple[ListedTool, ...] = LISTED, **front: Any) -> Any:
    return compile_agent_context(
        PROMPT, skill(tmp_path, **front), tools, run_id="run_0007", tenant="tenant-a"
    )


class TestSystemPrompt:
    def test_prompt_then_skill_then_output_contract(self, tmp_path: Path) -> None:
        system = compiled(tmp_path).system
        prompt, body, contract = (
            system.index("You extract entities."),
            system.index("## What exists"),
            system.index(SUBMIT_TOOL),
        )
        assert prompt < body < contract

    def test_skill_section_names_the_skill_ref(self, tmp_path: Path) -> None:
        assert "provider-a/code.item@0.1.0" in compiled(tmp_path).system

    def test_output_contract_names_the_schema_and_its_version(self, tmp_path: Path) -> None:
        system = compiled(tmp_path).system
        assert "urmp:skills/provider-a/code.item" in system
        assert "version 0.1.0" in system


class TestTools:
    def test_one_tool_per_read_grant_then_submit_result(self, tmp_path: Path) -> None:
        names = [tool.name for tool in compiled(tmp_path).tools]
        assert names == ["src-items-get", "src-items-list", SUBMIT_TOOL]

    def test_tool_order_does_not_depend_on_the_listing_order(self, tmp_path: Path) -> None:
        names = [tool.name for tool in compiled(tmp_path, tools=LISTED[::-1]).tools]
        assert names == ["src-items-get", "src-items-list", SUBMIT_TOOL]

    def test_tool_description_and_schema_come_from_the_gateway_listing(
        self, tmp_path: Path
    ) -> None:
        tool = compiled(tmp_path).tools[0]
        assert tool.description == "About src.items.get."
        assert tool.parameters == LISTED[0].input_schema

    def test_submit_result_takes_the_skill_schema(self, tmp_path: Path) -> None:
        loaded = skill(tmp_path)
        ctx = compile_agent_context(PROMPT, loaded, LISTED, run_id="run_0007", tenant="tenant-a")
        schema = json.loads((loaded.folder / "schema.json").read_text("utf-8"))
        expected = {key: value for key, value in schema.items() if key not in METADATA}
        assert ctx.tools[-1].parameters == expected

    def test_model_names_map_back_to_gateway_tools(self, tmp_path: Path) -> None:
        ctx = compiled(tmp_path)
        assert ctx.gateway_tool("src-items-list") == "src.items.list"

    @pytest.mark.parametrize("name", [SUBMIT_TOOL, "src-items-write", "src.items.list", "x"])
    def test_only_granted_read_tools_map_back(self, tmp_path: Path, name: str) -> None:
        assert compiled(tmp_path).gateway_tool(name) is None

    def test_model_tool_names_use_only_characters_every_provider_accepts(self) -> None:
        assert model_tool_name("ado.git.list_repos") == "ado-git-list_repos"

    def test_tool_name_over_the_provider_limit_is_refused(self, tmp_path: Path) -> None:
        long_name = "src.items." + "a" * 60
        tools = {"read": [{"name": long_name}]}
        write_skill(write_pack(tmp_path), front=CANONICAL, tools=tools)
        [loaded] = load_skill_pack(tmp_path).skills.values()
        with pytest.raises(ConfigError, match="64"):
            compile_agent_context(
                PROMPT, loaded, (listed(long_name),), run_id="run_0007", tenant="tenant-a"
            )


class TestGatewayAgreement:
    def test_granted_tool_the_gateway_does_not_list_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match=r"does not list src\.items\.get"):
            compiled(tmp_path, tools=LISTED[1:])

    def test_listed_tool_outside_the_skill_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match=r"lists src\.items\.other"):
            compiled(tmp_path, tools=(*LISTED, listed("src.items.other")))

    def test_tool_that_is_not_read_only_is_refused(self, tmp_path: Path) -> None:
        tools = (LISTED[0], listed("src.items.list", read_only=False))
        with pytest.raises(ConfigError, match=r"src\.items\.list is not read-only"):
            compiled(tmp_path, tools=tools)


class TestCaller:
    def test_caller_is_a_read_agent_bound_to_the_skill(self, tmp_path: Path) -> None:
        caller = compiled(tmp_path).caller
        assert (caller.principal, caller.role, caller.skill) == (
            "agent:entity_agent",
            Role.READ,
            "provider-a/code.item@0.1.0",
        )
        assert (caller.run_id, caller.tenant) == ("run_0007", "tenant-a")

    def test_allowlist_hash_covers_the_read_grants_only(self, tmp_path: Path) -> None:
        caller = compiled(tmp_path).caller
        assert caller.tool_allowlist_hash == tool_allowlist_hash(
            ["src.items.get", "src.items.list"]
        )

    def test_caller_can_be_minted_before_the_tools_are_listed(self, tmp_path: Path) -> None:
        loaded = skill(tmp_path)
        before = agent_caller(PROMPT, loaded, run_id="run_0007", tenant="tenant-a")
        ctx = compile_agent_context(PROMPT, loaded, LISTED, run_id="run_0007", tenant="tenant-a")
        assert ctx.caller == before


class TestOutput:
    def test_output_model_validates_the_skill_records(self, tmp_path: Path) -> None:
        output = compiled(tmp_path).output
        with pytest.raises(ValidationError):
            output.model_validate({"records": [{"name": 1}]})
        assert output.model_validate({"records": []}).model_dump() == {"records": ()}

    def test_skill_without_a_canonical_output_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="canonical"):
            compiled(tmp_path, canonical=None, schema=None)


def test_context_names_agent_prompt_and_skill(tmp_path: Path) -> None:
    ctx = compiled(tmp_path)
    assert (ctx.agent, ctx.prompt_version, ctx.skill) == (
        "entity_agent",
        "entity_agent@1",
        "provider-a/code.item@0.1.0",
    )


def test_context_carries_the_model_aliases_the_prompt_is_written_for(tmp_path: Path) -> None:
    prompt = make_prompt(model_aliases=["reasoning", "fast"])
    ctx = compile_agent_context(prompt, skill(tmp_path), LISTED, run_id="run_0007", tenant="t-a")
    assert ctx.model_aliases == ("reasoning", "fast")


def test_prompt_that_returns_another_contract_is_refused(tmp_path: Path) -> None:
    prompt = make_prompt(output_schema="MappingProposal")
    with pytest.raises(ConfigError, match="entity_agent@1 returns MappingProposal"):
        compile_agent_context(prompt, skill(tmp_path), LISTED, run_id="run_0007", tenant="t-a")


# An agent that works under a skill's read grants but submits its own contract (ADR-050).
class TestNamedOutput:
    def named(self, tmp_path: Path, output_schema: str = "UnknownFinding") -> Any:
        prompt = make_prompt(agent="unknown_investigator", output_schema=output_schema)
        return compile_agent_context(
            prompt, skill(tmp_path), LISTED, run_id="run_0007", tenant="t-a", output=UnknownFinding
        )

    def test_it_submits_the_named_contract_with_the_skills_tools(self, tmp_path: Path) -> None:
        ctx = self.named(tmp_path)
        assert ctx.output is UnknownFinding
        assert [tool.name for tool in ctx.tools] == ["src-items-get", "src-items-list", SUBMIT_TOOL]
        assert ctx.caller.principal == "agent:unknown_investigator"

    def test_the_system_prompt_names_the_contract_not_the_skill_records(
        self, tmp_path: Path
    ) -> None:
        system = self.named(tmp_path).system
        assert "Its input is a UnknownFinding." in system
        assert "records under records" not in system
        assert "## What exists" in system

    def test_the_prompt_must_return_the_named_contract(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="returns OrgProposal, not UnknownFinding"):
            self.named(tmp_path, output_schema="OrgProposal")


# The Mapping Agent reads a target skill's text and holds no tools (ADR-052).
def test_a_summary_context_can_carry_skill_texts(tmp_path: Path) -> None:
    prompt = make_prompt(agent="mapping_agent", output_schema="UnknownFinding")
    target = skill(tmp_path)
    ctx = compile_summary_context(
        prompt, UnknownFinding, run_id="run_0007", tenant="t-a", skills=(target,)
    )
    assert f"# Skill {target.ref}" in ctx.system
    assert "## What exists" in ctx.system
    assert ctx.system.index("## What exists") < ctx.system.index(SUBMIT_TOOL)
    assert [tool.name for tool in ctx.tools] == [SUBMIT_TOOL]
    assert ctx.caller is None
