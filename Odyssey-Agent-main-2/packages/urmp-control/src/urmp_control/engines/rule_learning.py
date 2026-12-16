import re
from collections.abc import Iterable, Mapping, Sequence

from pydantic import JsonValue
from urmp_contracts.mapping_proposals import DecidedMapping
from urmp_contracts.rules import RuleOrigin, RuleVersion, StoredRule

from urmp_control.engines.rule_search import rule_evidence

# generate_rule (doc 10, 11.3; ADR-065), the part that decides: an approved pending-rule
# mapping becomes a rule version, with no model call. The Mapping Agent already proposed the form
# and a human approved it; the sandbox decides whether it behaves.

# A candidate's form came from another approved rule, not from an agent this run.
LIBRARY_ORIGIN = "rule_library"


def rule_id_for(signature: str) -> str:
    return "rule:" + re.sub(r"[^A-Za-z0-9._:@>{}()/-]", "-", signature)[:250]


# Why a mapping cannot become a rule; None when it can.
def unlearnable(mapping: DecidedMapping) -> str | None:
    proposal = mapping.proposed.proposal
    if mapping.status != "pending_rule":
        return f"{mapping.proposed.item.id} is {mapping.status}, not a pending rule"
    if proposal.proposed_ir is None or proposal.github_lowering is None:
        return f"{mapping.proposed.item.id} proposes no form for GitHub to carry"
    return None


# The construct's own fields: what the item's maps emitted (scope, enforcement) comes from each
# item the rule later answers, never from this one (ADR-064).
def learned_rule(
    mapping: DecidedMapping,
    *,
    entity: str,
    emitted: Mapping[str, JsonValue],
    tenant: str,
    run_id: str,
    provider_pair: str,
    prompt_version: str,
    model_alias: str,
    evidence: str,
    version: int,
) -> RuleVersion:
    proposal = mapping.proposed.proposal
    if proposal.proposed_ir is None or proposal.github_lowering is None:
        raise ValueError(unlearnable(mapping) or "nothing to learn")
    # The form names its canonical type, which the item carries beside it.
    form = {"entity": entity,
            **{k: v for k, v in proposal.proposed_ir.items() if k not in emitted}}  # fmt: skip
    used = mapping.proposed.used_rule()
    origin = (
        RuleOrigin(agent=LIBRARY_ORIGIN, run_id=run_id, model="none", prompt_version=str(used.rule))
        if used is not None
        else RuleOrigin(
            agent="mapping_agent", run_id=run_id, model=model_alias, prompt_version=prompt_version
        )
    )
    return RuleVersion(
        rule_id=rule_id_for(proposal.source_signature), version=version, kind="mapping",
        source_signature=proposal.source_signature, provider_pair=provider_pair,
        scope=f"tenant:{tenant}",
        emit={"proposed_ir": form,
              "github_lowering": proposal.github_lowering.model_dump(mode="json")},
        lowering=proposal.lowering, origin=origin, evidence=evidence,
    )  # fmt: skip


# What a rule means: two versions alike in these are the same rule, whoever learned it when.
MEANING = ("kind", "source_signature", "provider_pair", "scope", "emit", "lowering")


def _meaning(rule: RuleVersion) -> tuple[JsonValue, ...]:
    dumped = rule.model_dump(mode="json")
    return tuple(dumped[field] for field in MEANING)


# The newest stored version that means the same is reused; otherwise the next number.
def version_for(rule: RuleVersion, stored: Sequence[StoredRule]) -> RuleVersion:
    for found in sorted(stored, key=lambda s: s.rule.version, reverse=True):
        if _meaning(found.rule) == _meaning(rule):
            return found.rule
    return rule.model_copy(update={"version": max((s.rule.version for s in stored), default=0) + 1})


# Promotion to global (doc 10, 11.4; ADR-066): opt-in, and only a rule that holds nothing of the
# tenant it was learned from. Names shorter than this are words, not names.
MIN_NAME = 3
GLOBAL_SCOPE = "global"


def _strings(value: JsonValue) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


# The tenant's names the rule still holds, anywhere in its form, lowering or signature.
def tenant_values(rule: RuleVersion, names: Iterable[str]) -> list[str]:
    held = [s.casefold() for s in [*_strings(rule.emit), rule.source_signature]]
    return sorted({n for n in names if len(n) >= MIN_NAME
                   and any(n.casefold() in s for s in held)})  # fmt: skip


# The global version of an approved tenant rule: the same meaning at scope global, with its
# evidence rebuilt from the form's shape alone, so no text of the tenant's travels with it.
def promoted_rule(source: RuleVersion, version: int) -> RuleVersion:
    evidence = form_evidence(source.kind, source.source_signature, source.emit)
    return source.model_copy(
        update={"scope": GLOBAL_SCOPE, "version": version, "evidence": evidence}
    )


# A rule's search text from its form's shape alone (a mapping's form, else the emit itself):
# the same text an item of that shape embeds as (ADR-064).
def form_evidence(kind: str, signature: str, emit: Mapping[str, JsonValue]) -> str:
    form = emit.get("proposed_ir")
    fields = form if isinstance(form, dict) else dict(emit)
    entity = fields.get("entity")
    shape = {k: v for k, v in fields.items() if k != "entity"}
    return rule_evidence(str(entity) if entity else kind, signature, shape)
