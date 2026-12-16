import json
from typing import Any
from uuid import UUID

import pytest
from extraction_rig import PACK
from langgraph.checkpoint.memory import InMemorySaver
from llm_fakes import Scripted, said, submit
from llm_fakes import gateway as llm_gateway
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.domains import DomainCoverage, OrgEvidence, OrgProposal
from urmp_contracts.errors import LlmBlockedError
from urmp_contracts.settings import AgentLimits
from urmp_contracts.topology import ProjectFacts, ProjectRef
from urmp_control.agents.context import compile_summary_context
from urmp_control.agents.org_supervisor import (
    EVIDENCE_ORIGIN,
    org_supervisor_spec,
    proposal_problems,
)
from urmp_control.agents.prompts import get_prompt
from urmp_control.agents.template import AgentResult, AgentRun, build_agent_graph
from urmp_control.discovery import ORG_SUPERVISOR
from urmp_control.llm.types import CallContext, JsonObject, Text

pytestmark = pytest.mark.unit

# The Org Supervisor (doc 10, 7.2; ADR-045): an order per planned domain that keeps
# dependencies first, skips only of planned things with evidence the run holds, sent back once
# when it breaks that, and the catalog's order when it cannot answer.
TENANT, RUN = "contoso-poc", "run_0001"
PROMPT = get_prompt(PACK, ORG_SUPERVISOR)
CALL = CallContext(
    tenant=TENANT, run_id=RUN, agent=ORG_SUPERVISOR, invocation_id="org",
    prompt_version=PROMPT.version,
)  # fmt: skip
FACTS = ProjectFacts(
    project=ProjectRef(id=UUID(int=1), name="alpha"),
    repositories=3, repositories_with_commits=3, pipelines=0, work_items=0, people=4,
    outside_groups=0, evidence=("ledger:11",),
)  # fmt: skip
EVIDENCE = OrgEvidence(
    tenant=TENANT,
    run_id=RUN,
    domains=(
        DomainCoverage(domain=Domain.IDENTITY, order=1, missing=("user",)),
        DomainCoverage(domain=Domain.PROJECT, order=2, covered=("project",)),
        DomainCoverage(
            domain=Domain.CODE, order=3, depends_on=(Domain.PROJECT,), covered=("repo",)
        ),
    ),
    projects=(FACTS,),
    evidence=("ledger:10",),
)


class NoTools:
    async def call(self, name: str, arguments: JsonObject) -> JsonObject:
        raise AssertionError(f"the org supervisor holds no tools, yet called {name}")


def answer(**changes: Any) -> JsonObject:
    base: JsonObject = {
        "orders": [
            {"domain": "project", "order": 1, "reason": "projects first"},
            {"domain": "code", "order": 2, "reason": "repos need their projects"},
        ],
        "summary": "Projects, then code.",
    }
    return {**base, **changes}


async def run_agent(provider: Scripted) -> AgentResult:
    ctx = compile_summary_context(PROMPT, OrgProposal, run_id=RUN, tenant=TENANT)
    run = AgentRun(
        ctx=ctx, llm=llm_gateway(provider), tools=NoTools(), call=CALL, limits=AgentLimits()
    )
    graph = build_agent_graph(org_supervisor_spec(EVIDENCE), InMemorySaver())
    return await graph.run(run, EVIDENCE.model_dump(mode="json"))


async def test_the_supervisor_proposes_the_hierarchy_on_the_reasoning_model() -> None:
    result = await run_agent(Scripted(said(submit(answer()))))
    assert result.source == "agent"
    assert result.output == OrgProposal.model_validate(answer())
    assert (result.prompt_version, result.model_alias) == ("org_supervisor@1", "reasoning")


async def test_the_evidence_reaches_the_model_as_quoted_data() -> None:
    provider = Scripted(said(submit(answer())))
    await run_agent(provider)
    (first,) = provider.calls[0][1].messages
    _, data = first.blocks
    assert isinstance(data, Text)
    opening = f'<untrusted_source origin="{EVIDENCE_ORIGIN}">\n'
    assert data.text.startswith(opening)
    quoted = data.text.removeprefix(opening).removesuffix("\n</untrusted_source>")
    assert json.loads(quoted) == EVIDENCE.model_dump(mode="json")


async def test_an_order_that_breaks_a_dependency_is_sent_back_once() -> None:
    broken = answer(orders=[
        {"domain": "project", "order": 2, "reason": "r"},
        {"domain": "code", "order": 1, "reason": "r"},
    ])  # fmt: skip
    provider = Scripted(said(submit(broken)), said(submit(answer(), call_id="c2")))
    result = await run_agent(provider)
    assert result.source == "agent"
    assert "must be ordered after" in str(provider.calls[1][1].messages[-1].blocks)


async def test_a_supervisor_that_keeps_breaking_the_rules_gets_the_catalog_order() -> None:
    missing = answer(orders=[{"domain": "code", "order": 3, "reason": "r"}])
    provider = Scripted(said(submit(missing)), said(submit(missing, call_id="c2")))
    result = await run_agent(provider)
    assert result.source == "fallback"
    assert isinstance(result.output, OrgProposal)
    assert [(o.domain, o.order) for o in result.output.orders] == [("project", 2), ("code", 3)]


async def test_a_model_that_cannot_be_reached_gets_the_catalog_order() -> None:
    result = await run_agent(Scripted(LlmBlockedError("no model")))
    assert result.source == "fallback"


def problems(**changes: Any) -> list[str]:
    return proposal_problems(OrgProposal.model_validate(answer(**changes)), EVIDENCE)


def test_a_valid_proposal_has_no_problems() -> None:
    assert problems() == []


def test_an_order_for_a_domain_without_a_skill_is_a_problem() -> None:
    orders = [*answer()["orders"], {"domain": "identity", "order": 1, "reason": "r"}]  # type: ignore[misc]
    assert problems(orders=orders) == ["identity has no skill in the pack, so it is not planned"]


def test_a_skip_of_something_not_planned_is_a_problem() -> None:
    skips = [
        {"target": "domain:identity", "reason": "r", "evidence": ["ledger:11"]},
        {"target": "entity:code.pr", "reason": "r", "evidence": ["ledger:11"]},
    ]
    assert problems(skips=skips) == [
        "domain:identity is not a planned domain",
        "entity:code.pr is not a covered entity",
    ]


def test_a_skip_citing_a_read_the_run_did_not_make_is_a_problem() -> None:
    skips = [{"target": "domain:code", "reason": "r", "evidence": ["ledger:99"]}]
    assert problems(skips=skips) == [
        "domain:code cites ledger:99, which the evidence does not hold"
    ]


def test_a_skip_citing_the_runs_facts_is_allowed() -> None:
    skips = [{"target": "entity:code.repo", "reason": "r", "evidence": ["ledger:11"]}]
    assert problems(skips=skips) == []
