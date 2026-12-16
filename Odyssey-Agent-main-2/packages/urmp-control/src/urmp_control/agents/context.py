import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType

from pydantic import BaseModel
from urmp_contracts.envelopes import CallerContext, ChatAlias, Role, tool_allowlist_hash
from urmp_contracts.errors import ConfigError
from urmp_contracts.prompts import SKILL_OUTPUT, AgentPrompt
from urmp_contracts.skills import Skill, schema_id, skill_output_model

from urmp_control.llm.gateway import SUBMIT_TOOL, submit_tool
from urmp_control.llm.types import JsonObject, ToolDef

# Compiles what one agent invocation gets from its skill (doc 10, 3.4; ADR-027): the system
# prompt, the tools, the output model and the caller its token is minted for.

# Bedrock allows [a-zA-Z0-9_-] up to 64 characters in a tool name and Gemini's call names allow
# no dots, so the model sees gateway names with "." as "-". Gateway names never hold "-".
MODEL_TOOL_NAME = re.compile(r"^[a-z0-9_-]{1,64}$")


def model_tool_name(gateway_name: str) -> str:
    return gateway_name.replace(".", "-")


# A tool name as a model wrote it, in its own form or half-converted, named as the gateway names
# it: since gateway names never hold "-", every "-" was a ".".
def gateway_tool_name(model_name: str) -> str:
    return model_name.strip().replace("-", ".")


# One tool as the gateway's tools/list shows it to the caller.
@dataclass(frozen=True, slots=True)
class ListedTool:
    name: str
    description: str
    input_schema: JsonObject
    read_only: bool


@dataclass(frozen=True, slots=True)
class AgentContext:
    agent: str
    prompt_version: str
    model_aliases: tuple[ChatAlias, ...]
    # None for an agent that works from summaries, not on a skill (catalog: source_summaries).
    skill: str | None
    system: str
    tools: tuple[ToolDef, ...]
    output: type[BaseModel]
    tenant: str
    run_id: str
    # The caller its gateway token is minted for; None for an agent that holds no gateway tool.
    caller: CallerContext | None
    gateway_tools: Mapping[str, str]

    # Model output names a tool; only the skill's read tools map back (coding standards).
    def gateway_tool(self, model_name: str) -> str | None:
        return self.gateway_tools.get(model_name)


def _skill_contract(skill: Skill) -> str:
    front = skill.front_matter
    return (
        f"Finish by calling {SUBMIT_TOOL} once. Its input is the output contract of this skill: "
        f"schema {schema_id(front)} version {front.version}, a list of {front.canonical} "
        "records under records."
    )


def _named_contract(output: type[BaseModel]) -> str:
    return f"Finish by calling {SUBMIT_TOOL} once. Its input is a {output.__name__}."


def _system(prompt: AgentPrompt, skill: Skill, contract: str) -> str:
    return "\n\n".join(
        (prompt.text.strip(), f"# Skill {skill.ref}", skill.body.strip(), f"# Output\n{contract}")
    )


def _read_tools(skill: Skill, listed: Sequence[ListedTool]) -> tuple[ListedTool, ...]:
    granted = set(skill.tools.read_grants()) if skill.tools is not None else set()
    by_name = {tool.name: tool for tool in listed}
    missing = sorted(granted - set(by_name))
    if missing:
        raise ConfigError(f"the gateway does not list {', '.join(missing)} for {skill.ref}")
    extra = sorted(set(by_name) - granted)
    if extra:
        raise ConfigError(f"the gateway lists {', '.join(extra)}, which {skill.ref} does not grant")
    for tool in by_name.values():
        if not tool.read_only:
            raise ConfigError(f"{tool.name} is not read-only; agents hold read tools only")
        if not MODEL_TOOL_NAME.match(model_tool_name(tool.name)):
            raise ConfigError(f"{tool.name} is too long for a model tool name (64 characters)")
    return tuple(by_name[name] for name in sorted(by_name))


# Minted into the agent's token before anything else, since listing tools needs it too. The
# gateway recomputes the hash from the same skill and refuses a token that does not match.
def agent_caller(prompt: AgentPrompt, skill: Skill, *, run_id: str, tenant: str) -> CallerContext:
    grants = skill.tools.read_grants() if skill.tools is not None else {}
    return CallerContext(
        run_id=run_id,
        tenant=tenant,
        principal=f"agent:{prompt.agent}",
        role=Role.READ,
        skill=skill.ref,
        tool_allowlist_hash=tool_allowlist_hash(grants),
    )


def compile_agent_context(
    prompt: AgentPrompt,
    skill: Skill,
    listed: Sequence[ListedTool],
    *,
    run_id: str,
    tenant: str,
    output: type[BaseModel] | None = None,
) -> AgentContext:
    returns = prompt.front_matter.output_schema
    if output is None:
        if returns != SKILL_OUTPUT:
            raise ConfigError(
                f"{prompt.version} returns {returns}; a skill context needs a prompt that "
                "returns the skill's output"
            )
        # Agents submit contract models only: a skill without a canonical type is refused.
        output = skill_output_model(skill.front_matter)
        contract = _skill_contract(skill)
    else:
        # An agent that reads with the skill's tools but submits its own contract (ADR-050).
        if returns != output.__name__:
            raise ConfigError(f"{prompt.version} returns {returns}, not {output.__name__}")
        contract = _named_contract(output)
    tools = _read_tools(skill, listed)
    caller = agent_caller(prompt, skill, run_id=run_id, tenant=tenant)
    return AgentContext(
        agent=prompt.agent,
        prompt_version=prompt.version,
        model_aliases=prompt.front_matter.model_aliases,
        skill=skill.ref,
        system=_system(prompt, skill, contract),
        tools=(
            *(ToolDef(model_tool_name(t.name), t.description, t.input_schema) for t in tools),
            submit_tool(output),
        ),
        output=output,
        tenant=tenant,
        run_id=run_id,
        caller=caller,
        gateway_tools=MappingProxyType({model_tool_name(t.name): t.name for t in tools}),
    )


# An agent that reads summaries, not a skill's tools (doc 10, 4.3: Topology Agent). It holds no
# tool but the submission, so it never gets a gateway token.
def compile_summary_context(
    prompt: AgentPrompt,
    output: type[BaseModel],
    *,
    run_id: str,
    tenant: str,
    skills: Sequence[Skill] = (),
) -> AgentContext:
    if prompt.front_matter.output_schema != output.__name__:
        raise ConfigError(
            f"{prompt.version} returns {prompt.front_matter.output_schema}, not {output.__name__}"
        )
    contract = _named_contract(output)
    return AgentContext(
        agent=prompt.agent,
        prompt_version=prompt.version,
        model_aliases=prompt.front_matter.model_aliases,
        skill=None,
        # Skills it reads as knowledge, such as a target skill for the Mapping Agent (ADR-052).
        system="\n\n".join(
            (
                prompt.text.strip(),
                *(f"# Skill {skill.ref}\n\n{skill.body.strip()}" for skill in skills),
                f"# Output\n{contract}",
            )
        ),
        tools=(submit_tool(output),),
        output=output,
        tenant=tenant,
        run_id=run_id,
        caller=None,
        gateway_tools=MappingProxyType({}),
    )
