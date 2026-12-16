import re
from dataclasses import replace
from typing import Any

import pytest
from ado_replay import AdoReplay
from extraction_rig import (
    PACK,
    PROMPT,
    REPO_RECORDINGS,
    REPO_SKILL,
    RUN,
    TENANT,
    URL,
    gateway_tools,
    recorded_project,
    records_map,
    routes,
)
from langgraph.checkpoint.memory import InMemorySaver
from llm_fakes import Scripted, said, submit
from llm_fakes import gateway as llm_gateway
from pydantic import BaseModel
from urmp_contracts.errors import ConfigError, ExtractionFailedError, LlmBlockedError
from urmp_contracts.settings import AgentLimits
from urmp_contracts.skills import Skill, SkillOutput
from urmp_control.agents.catalog import catalog_entry
from urmp_control.agents.context import compile_agent_context
from urmp_control.agents.entity import ENTITY_AGENT, entity_agent_spec
from urmp_control.agents.template import (
    AgentResult,
    AgentRun,
    build_agent_graph,
    checkpoint_serializer,
)
from urmp_control.engines.mapping.dsl import MapFile
from urmp_control.extraction import extract_with_skill
from urmp_control.gateway_client import list_gateway_tools
from urmp_control.llm.types import CallContext, JsonObject, Text, ToolCall, ToolReply

pytestmark = pytest.mark.unit

PROJECT = recorded_project("list_repos")
PROVIDER = REPO_SKILL.front_matter.provider
TASK: JsonObject = {"skill": REPO_SKILL.ref, "scope": {"project": PROJECT}}
CALL = CallContext(
    tenant=TENANT,
    run_id=RUN,
    agent=ENTITY_AGENT,
    invocation_id="inv-1",
    prompt_version=PROMPT.version,
)
REPOS = ToolCall(name="ado-git-list_repos", arguments={"project": PROJECT}, id="t1")
WIKIS = ToolCall(name="ado-wiki-list_wikis", arguments={"project": PROJECT}, id="t2")


def replay() -> AdoReplay:
    return AdoReplay(routes(*REPO_RECORDINGS))


async def expected() -> BaseModel:
    async with gateway_tools(replay()) as tools:
        return await extract_with_skill(
            REPO_SKILL,
            records_map(REPO_SKILL),
            {"project": PROJECT},
            tools,
            tenant=TENANT,
            pack_version=PACK.version,
        )


async def run_agent(
    provider: Scripted,
    *,
    skill: Skill = REPO_SKILL,
    map_file: MapFile | None = None,
    task: JsonObject = TASK,
) -> AgentResult:
    spec = entity_agent_spec(
        skill,
        map_file if skill.extractor is None else map_file or records_map(skill),
        tenant=TENANT,
        pack_version=PACK.version,
    )
    failure: Exception | None = None
    result: AgentResult | None = None
    # Raised outside the in-process app, whose task group would wrap the error in a group.
    async with gateway_tools(replay(), skill) as tools:
        listed = await list_gateway_tools(tools.http, URL)
        ctx = compile_agent_context(PROMPT, skill, listed, run_id=RUN, tenant=TENANT)
        run = AgentRun(
            ctx=ctx, llm=llm_gateway(provider), tools=tools, call=CALL, limits=AgentLimits()
        )
        graph = build_agent_graph(spec, InMemorySaver(serde=checkpoint_serializer()))
        try:
            result = await graph.run(run, task)
        except Exception as error:
            failure = error
    if failure is not None:
        raise failure
    assert result is not None
    return result


def with_record(output: BaseModel, **changes: Any) -> JsonObject:
    dumped: JsonObject = output.model_dump(mode="json")
    records = dumped["records"]
    assert isinstance(records, list)
    first = records[0]
    assert isinstance(first, dict)
    records[0] = {**first, **changes}
    return dumped


class TestAgent:
    async def test_agent_reads_with_its_tools_and_submits_the_records(self) -> None:
        output = await expected()
        provider = Scripted(said(REPOS, WIKIS), said(submit(output.model_dump(mode="json"))))
        result = await run_agent(provider)
        assert (result.source, result.output, result.tool_calls) == ("agent", output, 2)
        replies = provider.calls[1][1].messages[-1].blocks
        assert [r.content["status"] for r in replies if isinstance(r, ToolReply)] == ["ok", "ok"]

    async def test_task_message_names_the_entity_and_scope_only(self) -> None:
        output = await expected()
        provider = Scripted(said(submit(output.model_dump(mode="json"))))
        await run_agent(provider)
        (first,) = provider.calls[0][1].messages
        (text,) = first.blocks
        assert isinstance(text, Text)
        assert REPO_SKILL.front_matter.entity in text.text
        assert f'{{"project": "{PROJECT}"}}' in text.text
        assert f"ent:{TENANT}:{PROVIDER}:<scope>:repository:<source id>" in text.text
        assert "<scope> is $.project_id and <source id> is $.id" in text.text

    async def test_entity_agent_uses_its_catalog_model_alias(self) -> None:
        spec = entity_agent_spec(
            REPO_SKILL, records_map(REPO_SKILL), tenant=TENANT, pack_version=PACK.version
        )
        assert spec.model_alias == catalog_entry(ENTITY_AGENT).model_alias


class TestRecordRules:
    async def test_record_from_another_skill_is_sent_back(self) -> None:
        output = await expected()
        source = {"provider": PROVIDER, "ref": "x", "skill": f"{PROVIDER}/code.other@1.0.0"}
        provider = Scripted(
            said(submit(with_record(output, source=source))),
            said(submit(output.model_dump(mode="json"), "c2")),
        )
        result = await run_agent(provider)
        assert result.source == "agent"
        (reply,) = provider.calls[1][1].messages[-1].blocks
        assert isinstance(reply, ToolReply)
        assert f"source must name provider {PROVIDER}" in str(reply.content["error"])

    async def test_record_id_for_another_tenant_is_sent_back(self) -> None:
        output = await expected()
        assert isinstance(output, SkillOutput)
        other = output.records[0].id.replace(f"ent:{TENANT}:", "ent:other-tenant:")
        provider = Scripted(
            said(submit(with_record(output, id=other))),
            said(submit(output.model_dump(mode="json"), "c2")),
        )
        await run_agent(provider)
        (reply,) = provider.calls[1][1].messages[-1].blocks
        assert isinstance(reply, ToolReply)
        assert f"id must carry tenant {TENANT}" in str(reply.content["error"])


class TestFallback:
    async def test_invalid_submissions_fall_back_to_the_skill_extractor(self) -> None:
        provider = Scripted(said(submit({"records": "none"})), said(submit({}, "c2")))
        result = await run_agent(provider)
        assert (result.source, result.output) == ("fallback", await expected())
        assert result.fallback_reason is not None

    async def test_blocked_model_falls_back_to_the_skill_extractor(self) -> None:
        result = await run_agent(Scripted(LlmBlockedError("no")))
        assert (result.source, result.output) == ("fallback", await expected())

    async def test_skill_without_an_extractor_fails_extraction(self) -> None:
        skill = replace(
            REPO_SKILL,
            extractor=None,
            front_matter=REPO_SKILL.front_matter.model_copy(
                update={"extract_mode": None, "extractor": None}
            ),
        )
        with pytest.raises(ExtractionFailedError, match="LLM_BLOCKED: no; the skill has no"):
            await run_agent(Scripted(LlmBlockedError("no")), skill=skill)


class TestTask:
    async def test_task_for_another_skill_is_refused(self) -> None:
        task: JsonObject = {**TASK, "skill": f"{PROVIDER}/code.other@1.0.0"}
        with pytest.raises(ConfigError, match=f"not {re.escape(REPO_SKILL.ref)}"):
            await run_agent(Scripted(), task=task)

    async def test_malformed_task_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="entity task"):
            await run_agent(Scripted(), task={"scope": {}})

    def test_records_map_must_match_the_extractor(self) -> None:
        with pytest.raises(ConfigError, match="records map"):
            entity_agent_spec(REPO_SKILL, None, tenant=TENANT, pack_version=PACK.version)
