import pytest
from pack_builder import make_prompt
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.errors import ConfigError
from urmp_control.agents.catalog import CATALOG, AgentStatus, ToolAccess, catalog_entry
from urmp_control.agents.domain_supervisor import DOMAIN_SUPERVISOR
from urmp_control.agents.entity import ENTITY_AGENT
from urmp_control.agents.identity import IDENTITY_AGENT
from urmp_control.agents.investigator import UNKNOWN_INVESTIGATOR
from urmp_control.agents.mapping import MAPPING_AGENT
from urmp_control.agents.plan_reviewer import PLAN_REVIEWER
from urmp_control.agents.scenario_writer import SCENARIO_WRITER
from urmp_control.agents.target_supervisor import TARGET_SUPERVISOR
from urmp_control.agents.topology import TOPOLOGY_AGENT
from urmp_control.discovery import ORG_SUPERVISOR
from urmp_control.llm.types import CallContext

pytestmark = pytest.mark.unit

# Doc 10, 4.3: one row per agent type, in the doc's order, with 7.4's investigator after the
# entity sub-agent whose records it reads.
NODES = [
    "plan_domains",
    "topology_decision",
    "discover_domain",
    "extract_entity",
    "investigate_unknown",
    "resolve_identities",
    "propose_mapping",
    "snapshot_target",
    "review_org_plan",
    "validate_rule_in_sandbox",
    "generate_rule",
    "remediate",
    "explain_diff",
    "portal_chat",
]


def test_catalog_has_every_agent_of_the_plan_in_order() -> None:
    assert [entry.node for entry in CATALOG.values()] == NODES


@pytest.mark.parametrize("agent", list(CATALOG))
def test_agent_names_work_as_prompt_and_call_identities(agent: str) -> None:
    prompt = make_prompt(agent)
    call = CallContext(
        tenant="contoso-poc",
        run_id="run_0007",
        agent=agent,
        invocation_id="inv-1",
        prompt_version=prompt.version,
    )
    assert call.agent == CATALOG[agent].agent


def test_the_agents_built_so_far() -> None:
    built = [e.agent for e in CATALOG.values() if e.status is AgentStatus.BUILT]
    assert built == [
        ORG_SUPERVISOR, TOPOLOGY_AGENT, DOMAIN_SUPERVISOR, ENTITY_AGENT, UNKNOWN_INVESTIGATOR,
        IDENTITY_AGENT, MAPPING_AGENT, TARGET_SUPERVISOR, PLAN_REVIEWER, SCENARIO_WRITER,
    ]  # fmt: skip


# Doc 10, 8.2 (ADR-052): one per unmapped item, reading target skills, holding no tools.
def test_the_mapping_agent_reasons_from_target_skills_and_falls_back_to_a_gap() -> None:
    entry = catalog_entry(MAPPING_AGENT)
    assert (entry.tools, entry.model_alias, entry.per) == (
        ToolAccess.TARGET_SKILL, "reasoning", "unmapped item",
    )  # fmt: skip
    assert entry.output == "MappingProposal"


# Doc 10, 7.4 (ADR-050): one per unknown, under the read grants of the unknown's skill.
def test_the_investigator_reads_with_the_skills_tools_and_falls_back_to_unclear() -> None:
    entry = catalog_entry(UNKNOWN_INVESTIGATOR)
    assert (entry.tools, entry.model_alias, entry.per) == (ToolAccess.SKILL, "fast", "unknown")
    assert entry.output == "UnknownFinding"


def test_pipeline_translation_waits_for_track_b_and_chat_is_optional() -> None:
    assert catalog_entry("pipeline_translator").status is AgentStatus.TRACK_B
    assert catalog_entry("onboarding_assistant").status is AgentStatus.OPTIONAL


def test_one_domain_supervisor_runs_per_domain() -> None:
    assert catalog_entry("domain_supervisor").per == "domain"
    assert len(Domain) == 12


def test_unknown_agent_is_a_config_error() -> None:
    with pytest.raises(ConfigError, match="not in the agent catalog"):
        catalog_entry("helper_agent")
