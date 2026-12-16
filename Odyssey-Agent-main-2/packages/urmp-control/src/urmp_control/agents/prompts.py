from urmp_contracts.errors import ConfigError
from urmp_contracts.prompts import AgentPrompt
from urmp_contracts.skill_pack import SkillPack

from urmp_control.agents.catalog import CATALOG, AgentStatus, catalog_entry

# The prompt registry (doc 10, 4.4; ADR-032). Prompts load with the skill pack; this picks one
# for an agent and holds it to the catalog: the agent's model alias must be one the prompt is
# written for, and the prompt must return the agent's output contract.


def _problems(prompt: AgentPrompt) -> list[str]:
    entry = CATALOG.get(prompt.agent)
    if entry is None:
        return [f"{prompt.agent} is not in the agent catalog"]
    front = prompt.front_matter
    problems: list[str] = []
    if entry.model_alias not in front.model_aliases:
        problems.append(
            f"written for {', '.join(front.model_aliases)}; the catalog runs {entry.agent} on "
            f"{entry.model_alias}"
        )
    if front.output_schema != entry.output:
        problems.append(
            f"returns {front.output_schema}; the catalog says {entry.agent} returns {entry.output}"
        )
    return problems


# The latest version unless a run pinned one: a resumed or replayed run asks for the version it
# recorded.
def get_prompt(pack: SkillPack, agent: str, version: str | None = None) -> AgentPrompt:
    catalog_entry(agent)
    if version is not None:
        prompt = pack.prompts.get(version)
        if prompt is None or prompt.agent != agent:
            raise ConfigError(f"{pack.ref} has no prompt {version} for {agent}")
    else:
        own = [p for p in pack.prompts.values() if p.agent == agent]
        if not own:
            raise ConfigError(f"{pack.ref} has no prompt for {agent}")
        prompt = max(own, key=lambda p: p.number)
    problems = _problems(prompt)
    if problems:
        raise ConfigError(f"{prompt.version}: {'; '.join(problems)}")
    return prompt


# The whole check for CI and control-plane startup: every version, not only the latest, since a
# pinned run may ask for an older one.
def check_prompts(pack: SkillPack) -> list[str]:
    problems = [
        f"{version}: {problem}"
        for version, prompt in sorted(pack.prompts.items())
        for problem in _problems(prompt)
    ]
    prompted = {prompt.agent for prompt in pack.prompts.values()}
    problems += [
        f"{entry.agent} is built but the pack has no prompt for it"
        for entry in CATALOG.values()
        if entry.status is AgentStatus.BUILT and entry.agent not in prompted
    ]
    return problems
