import json
from collections.abc import Callable
from typing import Any

import pytest
from extraction_rig import PACK
from langgraph.checkpoint.memory import InMemorySaver
from llm_fakes import Scripted, said, submit
from llm_fakes import gateway as llm_gateway
from urmp_contracts.errors import LlmBlockedError
from urmp_contracts.mapping_proposals import MappingProposal
from urmp_contracts.mapping_run import MappingIssue, UnmappedItem, unmapped_id
from urmp_contracts.rules import RuleHit
from urmp_contracts.settings import AgentLimits
from urmp_control.agents.context import compile_summary_context
from urmp_control.agents.mapping import (
    EXAMPLES_ORIGIN,
    ITEM_ORIGIN,
    MAPPING_AGENT,
    mapping_agent_spec,
)
from urmp_control.agents.prompts import get_prompt
from urmp_control.agents.template import AgentResult, AgentRun, build_agent_graph
from urmp_control.llm.types import CallContext, JsonObject, Text

pytestmark = pytest.mark.unit

# The Mapping Agent (doc 10, 8.2; ADR-052) on the doc's reserved-names push policy, with the
# pack's GitHub ruleset skill as its knowledge.
TENANT, RUN = "contoso-poc", "run_0001"
PROMPT = get_prompt(PACK, MAPPING_AGENT)
RULESET = next(s for s in PACK.skills.values() if s.front_matter.provider == "github")
SIGNATURE = "ado.policy.push"
ISSUE = MappingIssue(
    item_key="item_" + "a" * 24, kind="unmapped", source_signature=SIGNATURE,
    item={"type_id": "db2b9b4c", "settings": {}}, call={"project": "project-a"},
    emitted={"scope": {"kind": "project", "project": "project-a"}, "enforcement": "blocking"},
)  # fmt: skip
ITEM = UnmappedItem(
    id=unmapped_id("inv_0123456789abcdef01234567", ISSUE.item_key),
    invocation_id="inv_0123456789abcdef01234567",
    skill="azure-devops/code.push-policy@0.1.0", entity="push_policy", issue=ISSUE,
)  # fmt: skip
CALL = CallContext(
    tenant=TENANT, run_id=RUN, agent=MAPPING_AGENT, invocation_id=ITEM.id,
    prompt_version=PROMPT.version,
)  # fmt: skip


class NoTools:
    async def call(self, name: str, arguments: JsonObject) -> JsonObject:
        raise AssertionError(f"the mapping agent holds no tools, yet called {name}")


def answer(**changes: Any) -> JsonObject:
    base: JsonObject = {
        "source_signature": SIGNATURE,
        "proposed_ir": {**ISSUE.emitted, "blocked_paths": ["**/CON", "**/PRN"]},
        "github_lowering": {"ruleset_rule": "file_path_restriction", "level": "organization",
                            "target": "repositories of project-a"},
        "lowering": "emulated",
        "caveats": ["trailing dots and spaces are not covered"],
        "confidence": 0.78,
        "evidence": ["github/code.ruleset: Gotchas, reserved names"],
        "reason": "Glob path restrictions emulate reserved names.",
    }  # fmt: skip
    return {**base, **changes}


async def run_agent(
    provider: Scripted,
    examples: tuple[RuleHit, ...] = (),
    lowers: Callable[[MappingProposal], str | None] | None = None,
) -> AgentResult:
    ctx = compile_summary_context(
        PROMPT, MappingProposal, run_id=RUN, tenant=TENANT, skills=(RULESET,)
    )
    run = AgentRun(
        ctx=ctx, llm=llm_gateway(provider), tools=NoTools(), call=CALL, limits=AgentLimits()
    )
    spec = mapping_agent_spec(
        ITEM, tenant=TENANT, provider="azure-devops", examples=examples, lowers=lowers
    )
    return await build_agent_graph(spec, InMemorySaver()).run(run, ITEM.model_dump(mode="json"))


async def test_the_agent_proposes_a_form_and_a_lowering_on_the_reasoning_model() -> None:
    result = await run_agent(Scripted(said(submit(answer()))))
    assert result.source == "agent"
    assert result.output == MappingProposal.model_validate(answer())
    assert (result.prompt_version, result.model_alias) == ("mapping_agent@1", "reasoning")


async def test_the_source_item_reaches_the_model_as_quoted_data() -> None:
    provider = Scripted(said(submit(answer())))
    await run_agent(provider)
    (first,) = provider.calls[0][1].messages
    instructions, data = first.blocks
    assert isinstance(instructions, Text)
    assert '"blocked_paths"' in instructions.text
    assert isinstance(data, Text)
    opening = f'<untrusted_source origin="{ITEM_ORIGIN}">\n'
    assert data.text.startswith(opening)
    quoted = data.text.removeprefix(opening).removesuffix("\n</untrusted_source>")
    assert json.loads(quoted) == {"item": ISSUE.item, "call": ISSUE.call, "emitted": ISSUE.emitted}


# Similar approved rules (ADR-064) follow the item as quoted data, without their approver.
async def test_rule_examples_follow_the_item_as_quoted_data() -> None:
    example = RuleHit.model_validate({
        "rule": {"rule_id": "rule:push.reserved", "version": 2}, "lowering": "emulated",
        "emit": {"proposed_ir": {"blocked_paths": ["**/CON"]}},
        "evidence": "entity: push_policy", "similarity": 0.78, "approved_by": "user:approver-a",
        "passed_validations": 3, "failed_validations": 1,
    })  # fmt: skip
    provider = Scripted(said(submit(answer())))
    await run_agent(provider, (example,))
    (first,) = provider.calls[0][1].messages
    _, _, note, data = first.blocks
    assert isinstance(note, Text)
    assert "examples, not answers" in note.text
    assert isinstance(data, Text)
    opening = f'<untrusted_source origin="{EXAMPLES_ORIGIN}">\n'
    assert data.text.startswith(opening)
    quoted = json.loads(data.text.removeprefix(opening).removesuffix("\n</untrusted_source>"))
    assert quoted == [
        {
            "rule": {"rule_id": "rule:push.reserved", "version": 2},
            "lowering": "emulated",
            "emit": {"proposed_ir": {"blocked_paths": ["**/CON"]}},
            "evidence": "entity: push_policy",
            "similarity": 0.78,
        }
    ]


async def test_the_system_prompt_carries_the_target_skill() -> None:
    provider = Scripted(said(submit(answer())))
    await run_agent(provider)
    system = provider.calls[0][1].system
    assert system is not None
    assert f"# Skill {RULESET.ref}" in system


async def test_a_form_the_canonical_model_refuses_is_sent_back_once() -> None:
    broken = answer(proposed_ir={"blocked_paths": ["**/CON"]})
    provider = Scripted(said(submit(broken)), said(submit(answer(), call_id="c2")))
    result = await run_agent(provider)
    assert result.source == "agent"
    assert "is not a valid push_policy" in str(provider.calls[1][1].messages[-1].blocks)


async def test_an_agent_that_cannot_answer_leaves_a_gap_for_a_human() -> None:
    result = await run_agent(Scripted(LlmBlockedError("no model")))
    assert result.source == "fallback"
    assert isinstance(result.output, MappingProposal)
    assert (result.output.lowering, result.output.proposed_ir) == ("gap", None)
    assert "a human decides" in result.output.reason


# A form that does not give the GitHub rule it claims is sent back with the maps' reason
# (ADR-065), as the live agent's reserved-names flag once was; its next answer is kept.
async def test_a_form_github_cannot_carry_is_sent_back_with_the_maps_reason() -> None:
    flag_only = answer(proposed_ir={**ISSUE.emitted, "block_reserved_names": True})

    def lowers(proposal: MappingProposal) -> str | None:
        form = proposal.proposed_ir or {}
        return None if "blocked_paths" in form else "needs a file path restriction pattern set"

    provider = Scripted(said(submit(flag_only)), said(submit(answer(), call_id="map-2")))
    result = await run_agent(provider, lowers=lowers)
    assert result.source == "agent"
    assert result.output == MappingProposal.model_validate(answer())
    resent = provider.calls[1][1].messages[-1]
    assert "needs a file path restriction pattern set" in str(resent)
