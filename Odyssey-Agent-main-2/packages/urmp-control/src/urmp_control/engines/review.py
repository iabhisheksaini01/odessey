from collections import Counter
from collections.abc import Iterable, Sequence

from pydantic import JsonValue
from urmp_contracts.access_run import AccessSummary
from urmp_contracts.digest import canonical_json, sha256_digest
from urmp_contracts.dry_run import OpDryRun
from urmp_contracts.envelopes import WouldAction
from urmp_contracts.errors import ConfigError
from urmp_contracts.human import HumanAnswer
from urmp_contracts.mapping_proposals import DecidedMapping
from urmp_contracts.plan_review import (
    SEVERITY_ORDER,
    EvidenceItem,
    Finding,
    PlanEvidence,
    PlanReview,
    ReviewRules,
    SourceChoice,
)
from urmp_contracts.waves import WavesSummary

from urmp_control.engines.mapping.engine import row_matches

# The plan review's rules (doc 10, 10.5; ADR-061). Pure: the activity reads the run's results
# and the pack's rules, and asks the agent.
CAUSES = {"source readable": "disabled", "source size": "too_large"}
CASCADE = "needs "


def _cause(r: OpDryRun) -> str:
    if r.detail and "refused it" in r.detail:
        return "refused"
    failed = [p.check for p in r.preconditions if p.status == "failed"]
    return next((CAUSES[c] for c in failed if c in CAUSES), "precondition")


# One evidence item before its id: kind, summary, facts, and which facts are private.
Raw = tuple[str, str, dict[str, JsonValue], tuple[str, ...]]


def _blocked(results: Sequence[OpDryRun]) -> list[Raw]:
    blocked = [r for r in results if r.would is WouldAction.BLOCKED_PRECONDITION]
    found: list[Raw] = []
    for r in blocked:
        if r.detail and r.detail.startswith(CASCADE):
            continue
        needs = f"{CASCADE}{r.entity} {r.target},"
        dependents = sum(1 for b in blocked if b.detail and b.detail.startswith(needs))
        facts: dict[str, JsonValue] = {
            "entity": r.entity, "target": r.target, "kind": r.kind, "cause": _cause(r),
            "detail": r.detail or "no detail", "dependents": dependents,
        }  # fmt: skip
        found.append(("blocked_op", f"{r.kind} {r.entity} {r.target}: {r.detail}", facts, ()))
    return found


# What an approver should look at, each item with an id of its kind and number.
def plan_evidence(
    tenant: str,
    run_id: str,
    results: Sequence[OpDryRun],
    waves: WavesSummary | None = None,
    access: AccessSummary | None = None,
    mappings: Iterable[DecidedMapping] = (),
    answers: Iterable[HumanAnswer] = (),
    library_rules: Iterable[tuple[str, str, str | None]] = (),
    source_choices: Iterable[SourceChoice] = (),
) -> PlanEvidence:
    raw = _blocked(results)
    raw += [("conflict", f"{r.kind} {r.entity} {r.target} conflicts with the target",
             {"entity": r.entity, "target": r.target, "kind": r.kind}, ())
            for r in results if r.would is WouldAction.CONFLICT]  # fmt: skip
    # The person's name is a private fact: approvers see it, the model does not.
    for w in access.widening if access else ():
        raw.append(("widening", f"an identity would widen on {', '.join(w.repositories)}",
                    {"principal": w.name, "repositories": ", ".join(w.repositories),
                     "count": len(w.repositories)}, ("principal",)))  # fmt: skip
    for f in waves.findings if waves else ():
        raw.append((f.kind, f.detail, {"detail": f.detail}, ()))
    for lane in waves.repositories if waves else ():
        if lane.gap:
            raw.append(("rule_gap", f"{lane.repository}: {lane.gap} rules GitHub cannot carry",
                        {"repository": lane.repository, "gap": lane.gap}, ()))  # fmt: skip
    for m in mappings:
        if m.status == "pending_rule":
            p = m.proposed.proposal
            facts: dict[str, JsonValue] = {"signature": p.source_signature,
                                           "confidence": p.confidence}  # fmt: skip
            raw.append(("pending_rule", f"{p.source_signature} waits for its sandbox test",
                        facts, ()))  # fmt: skip
    # Library rules the plan uses that are no longer simply approved: (rule, status, successor).
    for rule, status, successor in library_rules:
        if status != "approved":
            raw.append(("library_rule", f"{rule} is {status}",
                        {"rule": rule, "status": status,
                         "successor": successor or "none"}, ()))  # fmt: skip
    for a in answers:
        if a.kind == "decision" and a.reason:
            raw.append(("destructive_decision", f"{a.key}: {a.choice} by {a.by}",
                        {"decision": a.key, "choice": a.choice, "by": a.by,
                         "reason": a.reason}, ()))  # fmt: skip
    # What a human chose about an object before it was planned, such as a disabled source
    # (ADR-070); the person's name stays with the approvers.
    for c in source_choices:
        raw.append(("source_choice", f"{c.target}: {c.choice}",
                    {"target": c.target, "choice": c.choice, "by": c.by}, ("by",)))  # fmt: skip
    numbers: Counter[str] = Counter()
    items = []
    for kind, summary, facts, private in raw:
        numbers[kind] += 1
        items.append(EvidenceItem(id=f"{kind}:{numbers[kind]}", kind=kind, summary=summary,
                                  facts=facts, private=private))  # fmt: skip
    return PlanEvidence(tenant=tenant, run_id=run_id, items=tuple(items))


def _render(template: str, item: EvidenceItem, rule: str) -> str:
    try:
        return template.format_map({"summary": item.summary, **item.facts})
    except (KeyError, IndexError) as error:
        raise ConfigError(f"review rule {rule} names {error} that {item.kind} lacks") from None


# Each item gets the finding of the first rule of its kind whose conditions match its facts.
def rule_findings(evidence: PlanEvidence, rules: ReviewRules) -> list[Finding]:
    found: list[Finding] = []
    used: Counter[str] = Counter()
    for item in evidence.items:
        rule = next((r for r in rules.rules
                     if r.kind == item.kind and row_matches(r.when, item.facts)), None)  # fmt: skip
        if rule is None:
            continue
        used[rule.id] += 1
        suffix = f".{used[rule.id]}" if used[rule.id] > 1 else ""
        found.append(Finding(
            id=f"rule:{rule.id}{suffix}", severity=rule.severity, domain=rule.domain,
            issue=_render(rule.issue, item, rule.id),
            suggestion=_render(rule.suggestion, item, rule.id),
            evidence=(item.id,), source="rule",
        ))  # fmt: skip
    return found


def review_problems(review: PlanReview, evidence: PlanEvidence) -> list[str]:
    known = evidence.ids()
    return [
        f"finding {n} cites unknown evidence {cited}"
        for n, f in enumerate(review.findings, start=1)
        for cited in f.evidence
        if cited not in known
    ]


def agent_findings(review: PlanReview) -> list[Finding]:
    return [
        Finding(
            id=f"agent:{n}",
            severity=f.severity,
            domain=f.domain,
            issue=f.issue,
            suggestion=f.suggestion,
            evidence=f.evidence,
            source="agent",
        )
        for n, f in enumerate(review.findings, start=1)
    ]


# Rules' findings first, then the agent's; within each, most severe first.
def merged(rules: Sequence[Finding], agent: Sequence[Finding]) -> tuple[Finding, ...]:
    def order(f: Finding) -> tuple[int, int]:
        return (f.source == "agent", SEVERITY_ORDER[f.severity])

    return tuple(sorted([*rules, *agent], key=order))


def review_digest(findings: Sequence[Finding]) -> str:
    return sha256_digest(canonical_json([f.model_dump(mode="json") for f in findings]))
