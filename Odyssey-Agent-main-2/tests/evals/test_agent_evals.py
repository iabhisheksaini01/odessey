import os
from pathlib import Path

import httpx
import pytest
from eval_rig import eval_case, eval_tasks, run_entity_case
from extraction_rig import PACK
from gateway_stack import EXAMPLE
from llm_fakes import MemoryLlmCallStore
from urmp_contracts.settings import load_settings
from urmp_contracts.skills import Skill
from urmp_control.agents.entity import ENTITY_AGENT
from urmp_control.agents.template import AgentResult
from urmp_control.evals import EvalTask, run_agent_evals
from urmp_control.llm.providers import llm_gateway_from_settings
from urmp_secrets.env import EnvSecretBackend

# run_agent_evals (doc 10, 4.6; ADR-034) with the profile's real model: every skill eval set in
# the pack, through the real gateway on the skill's recordings. Run it after a prompt, model or
# skill change:
#   URMP_EVALS=1 GEMINI_API_KEY=... uv run pytest -m eval
# URMP_EVAL_PROFILE picks another profile (its llm section and agent limits are used).
pytestmark = [
    pytest.mark.eval,
    pytest.mark.skipif(os.environ.get("URMP_EVALS") != "1", reason="set URMP_EVALS=1"),
]
SKILLS = [skill for skill in PACK.skills.values() if skill.evals is not None]


@pytest.mark.parametrize("skill", SKILLS, ids=[s.ref for s in SKILLS])
async def test_entity_agent_meets_the_skills_eval_gate(skill: Skill) -> None:
    assert skill.evals is not None
    settings = load_settings(Path(os.environ.get("URMP_EVAL_PROFILE", EXAMPLE)), dict(os.environ))
    backends = {"env": EnvSecretBackend(os.environ)}
    async with httpx.AsyncClient(timeout=120) as client:
        llm = llm_gateway_from_settings(settings.llm, client, backends, MemoryLlmCallStore())
        runs: list[str] = []

        async def run_case(task: EvalTask) -> AgentResult:
            runs.append(task.id)
            return await run_entity_case(
                skill,
                eval_case(skill, task.id),
                llm,
                run_id=f"run_eval{len(runs)}",
                limits=settings.agents,
            )

        report = await run_agent_evals(
            ENTITY_AGENT,
            eval_tasks(skill),
            run_case,
            min_field_accuracy=skill.evals.min_field_accuracy,
        )
    summary = (
        f"schema validity {report.schema_validity:.3f}, field accuracy {report.field_accuracy:.3f}"
    )
    assert report.passed, "\n".join([summary, *report.problems()])
