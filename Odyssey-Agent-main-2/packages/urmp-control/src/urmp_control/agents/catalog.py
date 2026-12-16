from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

from urmp_contracts.errors import ConfigError
from urmp_contracts.prompts import SKILL_OUTPUT

from urmp_control.llm.types import ChatAlias

# The POC agent catalog (doc 10, 4.3; ADR-031): every agent type, the node that runs it, its
# model alias, what it may read, what it returns and what runs when it fails. Each agent's
# output contract and fallback are built in the phase named by specified_in. output is a contract
# name, or SKILL_OUTPUT for the output contract of the skill the agent works on; a prompt must
# name the same (ADR-032).


class ToolAccess(StrEnum):
    INDEX = "index"  # the skills index (and probe counts), no tools
    SOURCE_SUMMARIES = "source_summaries"
    SKILL = "skill"  # the read grants of the skill it works on
    IDENTITY = "identity"
    TARGET_SKILL = "target_skill"
    TARGET = "target"
    PLAN = "plan"  # schedules and analytics for the plan under review
    SANDBOX = "sandbox"
    LEDGER = "ledger"  # source and target reads plus the ledger
    BOTH_SIDES = "both_sides"
    USER_KIT = "user_kit"


class AgentStatus(StrEnum):
    BUILT = "built"
    PLANNED = "planned"
    TRACK_B = "track_b"  # pipeline translation, after Tracks A and C
    OPTIONAL = "optional"


@dataclass(frozen=True, slots=True)
class CatalogEntry:
    agent: str
    title: str
    node: str
    model_alias: ChatAlias
    tools: ToolAccess
    output: str
    fallback: str
    specified_in: str
    status: AgentStatus
    per: str | None = None  # one invocation per domain, entity and so on


_ENTRIES = (
    CatalogEntry(
        "org_supervisor", "Org Supervisor", "plan_domains", "reasoning", ToolAccess.INDEX,
        "OrgProposal", "the domain catalog's order, no skips", "7.2", AgentStatus.BUILT,
    ),
    CatalogEntry(
        "topology_agent", "Topology Agent", "topology_decision", "reasoning",
        ToolAccess.SOURCE_SUMMARIES, "TopologyProposal", "option A, needs_human_decision",
        "6.2", AgentStatus.BUILT,
    ),
    CatalogEntry(
        "domain_supervisor", "Domain supervisor", "discover_domain", "fast", ToolAccess.INDEX,
        "ModeProposal", "every entity in its declared mode, judged by the volume rule", "7.1",
        AgentStatus.BUILT, per="domain",
    ),
    CatalogEntry(
        "entity_agent", "Entity sub-agent", "extract_entity", "fast", ToolAccess.SKILL,
        SKILL_OUTPUT, "the skill's extractor, else extraction_failed",
        "7.1", AgentStatus.BUILT, per="skill and scope",
    ),
    CatalogEntry(
        "unknown_investigator", "Unknown Investigator", "investigate_unknown", "fast",
        ToolAccess.SKILL, "UnknownFinding", "classification unclear; a human decides", "7.4",
        AgentStatus.BUILT, per="unknown",
    ),
    CatalogEntry(
        "identity_agent", "Identity Agent", "resolve_identities", "fast", ToolAccess.IDENTITY,
        "IdentityProposal", "leave unresolved for a human decision", "8.3",
        AgentStatus.BUILT, per="ambiguous identity",
    ),
    CatalogEntry(
        "mapping_agent", "Mapping Agent", "propose_mapping", "reasoning",
        ToolAccess.TARGET_SKILL, "MappingProposal", "lowering gap; a human decides", "8.2",
        AgentStatus.BUILT, per="unmapped item",
    ),
    CatalogEntry(
        "target_supervisor", "Target Supervisor", "snapshot_target", "fast", ToolAccess.TARGET,
        "TargetReadPlan", "snapshot every entity type in the desired state", "9.1",
        AgentStatus.BUILT,
    ),
    CatalogEntry(
        "plan_reviewer", "Plan Reviewer", "review_org_plan", "reasoning", ToolAccess.PLAN,
        "PlanReview", "the rules' findings alone; the plan still needs human approval", "10.5",
        AgentStatus.BUILT,
    ),
    CatalogEntry(
        "scenario_writer", "Scenario Agent", "validate_rule_in_sandbox", "reasoning",
        ToolAccess.INDEX, "ScenarioDraft", "no scenario; the rule waits for one", "11.3",
        AgentStatus.BUILT, per="learned rule",
    ),
    CatalogEntry(
        "pipeline_translator", "Pipeline Translation", "generate_rule", "reasoning",
        ToolAccess.SANDBOX, "RuleProposal", "Actions Importer output only, flagged", "11",
        AgentStatus.TRACK_B,
    ),
    CatalogEntry(
        "remediation_agent", "Remediation Agent", "remediate", "reasoning", ToolAccess.LEDGER,
        "RemediationProposal", "hold for a human", "13", AgentStatus.PLANNED, per="finding",
    ),
    CatalogEntry(
        "verification_gap_agent", "Verification Gap Agent", "explain_diff", "reasoning",
        ToolAccess.BOTH_SIDES, "DiffExplanation", "diff stays unexplained, blocks the receipt",
        "13", AgentStatus.PLANNED, per="diff",
    ),
    CatalogEntry(
        "onboarding_assistant", "Onboarding Assistant", "portal_chat", "fast",
        ToolAccess.USER_KIT, "chat", "static kit page", "15", AgentStatus.OPTIONAL,
    ),
)  # fmt: skip

CATALOG = MappingProxyType({entry.agent: entry for entry in _ENTRIES})


def catalog_entry(agent: str) -> CatalogEntry:
    entry = CATALOG.get(agent)
    if entry is None:
        raise ConfigError(f"{agent} is not in the agent catalog")
    return entry
