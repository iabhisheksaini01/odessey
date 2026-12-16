import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

import httpx
from ado_replay import ORG, ado_client
from extraction_rig import PACK, URL, records_map
from gateway_fakes import SCOPES, gateway, token
from langgraph.checkpoint.memory import InMemorySaver
from mcp_helpers import http
from pydantic import BaseModel, JsonValue
from urmp_contracts.settings import AgentLimits
from urmp_contracts.skills import EVALS_DIR, EvalCase, Skill
from urmp_control.agents.context import agent_caller, compile_agent_context
from urmp_control.agents.entity import ENTITY_AGENT, entity_agent_spec
from urmp_control.agents.prompts import get_prompt
from urmp_control.agents.template import (
    AgentResult,
    AgentRun,
    build_agent_graph,
    checkpoint_serializer,
)
from urmp_control.evals import EVAL_TENANT, EvalTask
from urmp_control.extraction import extract_with_skill
from urmp_control.gateway_client import GatewayTools, list_gateway_tools
from urmp_control.llm.gateway import LlmGateway
from urmp_control.llm.types import CallContext
from urmp_gateway.toolboxes.ado import ADO_TOOLS

# Runs one skill's eval cases (doc 10, 4.6; ADR-034): the real gateway and real ADO tools serve
# the skill's own recordings, the entity agent runs on the pack's prompt, and only the model is
# chosen by the caller (scripted in unit tests, the profile's model in the eval suite).

EVAL_SCOPES = replace(SCOPES, tenant=EVAL_TENANT)


# Every recording in the skill's fixtures, by request path. A request nobody recorded gets a
# 404, which the tool reports to the agent as NOT_FOUND: an agent may look for more than the
# recordings hold, and that is part of what is evaluated.
# Responses are found by host, path and parameters: one path may hold several recordings, such
# as the Graph groups of each project's scope, or one project read with and without its
# capabilities by two skills. A path with one recording answers whatever its parameters.
class SkillRecordings:
    def __init__(self, *skills: Skill) -> None:
        self.records: dict[str, dict[str, Any]] = {}
        self.exact: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.paths: dict[str, int] = {}
        for skill, case in ((s, c) for s in skills for c in s.fixtures):
            for name in case.responses:
                self.add(json.loads((skill.folder / "fixtures" / name).read_text("utf-8")))
        self.unrecorded: list[str] = []

    def add(self, record: dict[str, Any]) -> None:
        request = record["request"]
        key = _key(request.get("host", HOST), request["path"], request["params"])
        if key not in self.exact:
            self.exact[key] = record
            self.paths[request["path"]] = self.paths.get(request["path"], 0) + 1
        self.records.setdefault(request["path"], record)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode().split("?")[0].removeprefix(f"/{ORG}")
        record = self.exact.get(_key(request.url.host, path, dict(request.url.params)))
        if record is None and self.paths.get(path) == 1:
            record = self.records[path]
        if record is None:
            self.unrecorded.append(path)
            return httpx.Response(404, json={"message": "not recorded"})
        return httpx.Response(record["status"], json=record["body"], headers=record["headers"])


HOST = "dev.azure.com"


def _key(host: str, path: str, params: dict[str, str]) -> tuple[str, str, str]:
    return host, path, json.dumps(params, sort_keys=True)


def expected_output(skill: Skill, case: EvalCase) -> JsonValue:
    loaded: JsonValue = json.loads((skill.folder / EVALS_DIR / case.expected).read_text("utf-8"))
    return loaded


def eval_tasks(skill: Skill) -> list[EvalTask]:
    assert skill.evals is not None
    return [EvalTask(case.id, expected_output(skill, case)) for case in skill.evals.cases]


def eval_case(skill: Skill, case_id: str) -> EvalCase:
    assert skill.evals is not None
    return next(case for case in skill.evals.cases if case.id == case_id)


@asynccontextmanager
async def skill_tools(
    skill: Skill, run_id: str, recordings: SkillRecordings | None = None
) -> AsyncIterator[GatewayTools]:
    assert skill.tools is not None
    gw = gateway(
        specs=ADO_TOOLS,
        clients={"ado": ado_client(recordings or SkillRecordings(skill))},
        skill_tools={skill.ref: skill.tools.read_grants()},
        scopes=EVAL_SCOPES,
    )
    caller = agent_caller(get_prompt(PACK, ENTITY_AGENT), skill, run_id=run_id, tenant=EVAL_TENANT)
    async with http(gw, {"Authorization": f"Bearer {token(caller)}"}) as client:
        yield GatewayTools(client, URL)


async def extract_case(skill: Skill, case: EvalCase) -> BaseModel:
    failure: Exception | None = None
    async with skill_tools(skill, "run_eval") as tools:
        try:
            output = await extract_with_skill(
                skill,
                records_map(skill),
                dict(case.scope),
                tools,
                tenant=EVAL_TENANT,
                pack_version=PACK.version,
            )
        except Exception as error:
            failure = error
    if failure is not None:
        raise failure
    return output


# One run per case, so a case cannot spend another's budget.
async def run_entity_case(
    skill: Skill,
    case: EvalCase,
    llm: LlmGateway,
    *,
    run_id: str,
    limits: AgentLimits | None = None,
    recordings: SkillRecordings | None = None,
) -> AgentResult:
    prompt = get_prompt(PACK, ENTITY_AGENT)
    spec = entity_agent_spec(
        skill,
        records_map(skill) if skill.extractor is not None else None,
        tenant=EVAL_TENANT,
        pack_version=PACK.version,
    )
    call = CallContext(
        tenant=EVAL_TENANT,
        run_id=run_id,
        agent=ENTITY_AGENT,
        invocation_id=case.id,
        prompt_version=prompt.version,
    )
    failure: Exception | None = None
    result: AgentResult | None = None
    # Raised outside the in-process app, whose task group would wrap the error in a group.
    async with skill_tools(skill, run_id, recordings) as tools:
        listed = await list_gateway_tools(tools.http, URL)
        ctx = compile_agent_context(prompt, skill, listed, run_id=run_id, tenant=EVAL_TENANT)
        run = AgentRun(ctx=ctx, llm=llm, tools=tools, call=call, limits=limits or AgentLimits())
        graph = build_agent_graph(spec, InMemorySaver(serde=checkpoint_serializer()))
        try:
            result = await graph.run(run, {"skill": skill.ref, "scope": dict(case.scope)})
        except Exception as error:
            failure = error
    if failure is not None:
        raise failure
    assert result is not None
    return result
