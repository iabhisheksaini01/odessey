from collections import Counter
from collections.abc import Sequence

from urmp_contracts.access_run import AccessSummary
from urmp_contracts.bulk import SnapshotDecision
from urmp_contracts.checklist import ChecklistItem
from urmp_contracts.discovery import DomainPlan, DomainResult, EntityExtractionPlan
from urmp_contracts.dry_run import DryRunSummary
from urmp_contracts.foundation import FoundationReport
from urmp_contracts.human import HumanAnswer
from urmp_contracts.identity_map import IdentityLink, ResolvedIdentities
from urmp_contracts.mapping_proposals import CONFIDENT, DecidedMapping, ProposedMapping
from urmp_contracts.org_dag import OrgDagSummary
from urmp_contracts.plan_review import PlanReviewResult
from urmp_contracts.plan_seal import PlanApproval, SealedPlan
from urmp_contracts.providers import ProviderResolution
from urmp_contracts.reconcile import ReconcileSummary
from urmp_contracts.rules import RuleRef
from urmp_contracts.target_snapshot import PlannedTargetReads, TargetSnapshot
from urmp_contracts.topology import TopologyQuestion
from urmp_contracts.unknowns import InvestigatedUnknown
from urmp_contracts.waves import WavesSummary

# The run's story (ADR-045): what each step decided and why, in plain lines, for the Temporal UI's
# current details, the `story` query and `urmp-control explain`. Who decided is always named: a
# rule, an agent (AI) with the reason it gave, its fallback, or a human. Pure text from step
# outputs, so the workflow stays deterministic.
MAX_REASON = 300


def _cut(text: str) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= MAX_REASON else flat[: MAX_REASON - 3] + "..."


def _by(source: str, agent: str, reason: str | None = None) -> str:
    if source == "agent":
        return f"{agent} (AI)"
    return f"{agent} fallback ({_cut(reason)})" if reason else f"{agent} fallback"


def providers_story(resolution: ProviderResolution) -> list[str]:
    source, target = resolution.source, resolution.target
    stops = [c.id for c in resolution.constraints if c.hard_stop]
    return [
        f"Providers (rule, no AI): source {source.endpoint} is {source.flavor}"
        f"{f' in {source.region}' if source.region else ''}; target {target.endpoint} is "
        f"{target.flavor}{f' on the {target.plan} plan' if target.plan else ''}. "
        f"Hard stops: {', '.join(stops) or 'none'}."
    ]


def topology_story(question: TopologyQuestion) -> list[str]:
    proposal = question.proposal
    lines = [
        f"Topology: {_by(question.source, 'Topology Agent', question.reason)} recommends "
        f"{proposal.recommended}, because: {_cut(proposal.reason)}"
    ]
    lines += [
        f"  suggests {e.suggest} for project {e.project}: {_cut(e.reason)}"
        for e in proposal.exceptions
    ]
    return lines


def foundation_story(report: FoundationReport) -> list[str]:
    changes = [c.id for c in report.checks if c.status == "change"]
    left = [f"{c.id} ({c.status})" for c in report.open_items()]
    return [
        f"Target foundation (rule, dry run): {len(changes)} writes planned"
        f"{f' ({", ".join(changes)})' if changes else ''}; left for a human: "
        f"{', '.join(left) or 'nothing'}."
    ]


def org_story(plan: DomainPlan) -> list[str]:
    lines = [f"Org plan: {_by(plan.source, 'Org Supervisor', plan.reason)}"
             f"{f' says: {_cut(plan.summary)}' if plan.summary else ''}"]  # fmt: skip
    for order in plan.orders():
        for task in order:
            catalog = plan.catalog_order.get(task.domain)
            moved = f", catalog had {catalog}" if catalog not in (None, task.order) else ""
            why = f": {_cut(task.reason)}" if task.reason else ""
            lines.append(f"  order {task.order}{moved}: {task.domain}{why}")
    lines += [f"  proposes skipping {s.kind} {s.target}: {_cut(s.reason)}" for s in plan.proposed]
    domains = sum(1 for s in plan.skipped if s.kind == "domain")
    entities = sum(1 for s in plan.skipped if s.kind == "entity")
    if domains or entities:
        lines.append(f"  not planned yet: {domains} domains, {entities} entities without a skill")
    return lines


def domain_story(plan: EntityExtractionPlan) -> list[str]:
    lines = [f"Modes for {plan.domain}: {_by(plan.source, 'domain supervisor', plan.reason)}"]
    for i in plan.invocations:
        entity = i.skill.partition("/")[2].partition("@")[0]
        scope = ", ".join(i.scope.values()) or "org"
        count = f"{i.volume} items" if i.volume is not None else "count unknown"
        who = {"agent": "AI", "rule": "rule override", "declared": "skill default"}[i.mode_source]
        why = f": {_cut(i.mode_reason)}" if i.mode_reason else ""
        lines.append(f"  {entity} in {scope} ({count}) -> {i.mode} [{who}]{why}")
    lines += [f"  skipped {s.skill}: {_cut(s.reason)}" for s in plan.skipped]
    return lines


def snapshot_story(decision: SnapshotDecision) -> list[str]:
    jobs = sum(len(g.operations) for g in decision.grants.values())
    if decision.approved:
        return [f"Bulk snapshots: {jobs} jobs approved."]
    return ["Bulk snapshots: skipped; those scopes are reported as skipped."]


def answer_story(answer: HumanAnswer) -> list[str]:
    return [f"Human: {answer.by} answered {answer.key} with {answer.choice}."]


# Who answers is a human operator; nothing waits for the answer (ADR-049).
def checklist_story(items: Sequence[ChecklistItem]) -> list[str]:
    blocking = sum(item.blocking for item in items)
    lines = [f"Checklist for an operator (human): {len(items)} items, {blocking} blocking plan "
             "approval. The run goes on."]  # fmt: skip
    for item in items:
        mark = " [blocking]" if item.blocking else ""
        lines.append(f"  {item.id}{mark}: {_cut(item.question)} ({' / '.join(item.choices)})")
    return lines


# Who classified each unknown, on what evidence; a human confirms each one (ADR-050).
def unknowns_story(items: Sequence[InvestigatedUnknown]) -> list[str]:
    lines = [f"Unknowns: {len(items)} found by the skills' rules (rule, no AI); each is "
             "classified by the Unknown Investigator and confirmed by a human."]  # fmt: skip
    for item in items:
        finding = item.finding
        who = "AI" if item.source == "agent" else f"fallback: {_cut(item.reason or '')}"
        producer = f" by {finding.producer}" if finding.producer else ""
        lines.append(
            f"  {item.unknown.kind} {item.unknown.record_id} -> {finding.classification}{producer} "
            f"[{who}]: {_cut(finding.reason)}"
        )
        lines += [f"    evidence: {_cut(line)}" for line in finding.evidence]
    return lines


# What the Mapping Agent proposes for each unmapped item, and what a human decided (ADR-052).
def mappings_story(items: Sequence[ProposedMapping]) -> list[str]:
    lines = [f"Mapping: {len(items)} unmapped items; the rule library answers first (rule, no "
             "AI), then the Mapping Agent. Each proposal is unverified until a human approves "
             f"it; an agent's that is emulated or under {CONFIDENT} confidence, or a similar "
             "rule's, waits for the sandbox."]  # fmt: skip
    for item in items:
        p = item.proposal
        who = _proposer(item)
        via = p.github_lowering
        lowered = f" via {via.ruleset_rule} ({via.level}, {via.target})" if via else ""
        lines.append(
            f"  {item.item.entity} {p.source_signature} -> {p.lowering}{lowered}, confidence "
            f"{p.confidence:.2f} [{who}]: {_cut(p.reason)}"
        )
        lines += [f"    caveat: {_cut(caveat)}" for caveat in p.caveats]
    return lines


# Who proposed: the rule library (no AI), the Mapping Agent, or its fallback (ADR-064).
def _proposer(item: ProposedMapping) -> str:
    match, hit = item.rule, item.used_rule()
    if hit is not None:
        if hit.similarity is None:
            return f"rule {hit.rule}, exact, {hit.passed_validations} validations"
        return f"rule {hit.rule}, {hit.similarity:.2f} similar, needs a sandbox run"
    who = "AI" if item.source == "agent" else f"fallback: {_cut(item.reason or '')}"
    if match is not None and match.set_aside is not None and match.hit is not None:
        who += f"; rule {match.hit.rule} set aside: {_cut(match.set_aside)}"
    if match is not None and match.examples:
        who += f", {len(match.examples)} rule examples"
    return who


# Pending rules stored in the rule library and the validations started for them (ADR-065).
def learned_rules_story(
    started: Sequence[tuple[RuleRef, str]], skipped: Sequence[str]
) -> list[str]:
    lines = [f"Rule library (rule, no AI): {len(started)} pending rules stored; each is "
             "validated in the sandbox on its own, after a rule approver approves its scenario. "
             "This run does not wait for them."]  # fmt: skip
    lines += [f"  {rule}: validation {workflow_id}" for rule, workflow_id in started]
    lines += [f"  not stored: {_cut(why)}" for why in skipped]
    return lines


def decided_mappings_story(items: Sequence[DecidedMapping]) -> list[str]:
    return [f"  {d.proposed.item.id}: {d.status.replace('_', ' ')}" for d in items]


def _fate(link: IdentityLink) -> str:
    t = link.target
    parts = [f"{link.decision} by {link.method}"]
    if t.github_login:
        parts.append(f"login {t.github_login}")
    if t.org_role:
        parts.append(f"role {t.org_role}")
    if t.invite:
        parts.append(f"invite by {t.invite}")
    if t.outside_collaborator:
        parts.append(f"outside collaborator on {', '.join(t.repos) or 'no repository'}")
    if t.mannequin:
        parts.append(f"mannequin, {link.commits or 0} commits")
    if link.proposed:
        parts.append(
            f"Identity Agent (AI) proposes {link.proposed}, confidence {link.confidence:.2f}"
        )
    return "; ".join(parts)


# Who decided each identity's fate: a rule of the ladder, the Identity Agent, or a human.
def identities_story(resolved: ResolvedIdentities) -> list[str]:
    counts = Counter(link.decision for link in resolved.links)
    summary = ", ".join(f"{n} {fate}" for fate, n in sorted(counts.items()))
    lines = [f"Identities (rule: resolution ladder): {len(resolved.links)} identities, {summary}."]
    lines += [f"  skipped {_cut(reason)}" for reason in resolved.skipped]
    lines += [f"  {link.name or link.identity_id} ({link.kind}) -> {_fate(link)}"
              for link in resolved.links]  # fmt: skip
    return lines


def settled_identities_story(links: Sequence[IdentityLink]) -> list[str]:
    return [f"  {link.name or link.identity_id} -> {_fate(link)}" for link in links]


# What effective access compiled to, and who decided a widening (ADR-054).
def access_story(summary: AccessSummary) -> list[str]:
    rules = ", ".join(f"{n} {kind}" for kind, n in summary.rules.items()) or "none"
    lines = [
        f"Access (rule): {summary.identities} identities on {summary.repositories} repositories; "
        f"{summary.grants} grants ({summary.flagged} flagged), {summary.bypasses} bypass grants, "
        f"rules: {rules}."
    ]
    if summary.matrix is not None:
        lines.append(f"  access matrix: {summary.matrix.key} ({summary.matrix.records} rows)")
    lines += [
        f"  widens to admin: {w.name} ({w.principal.kind}) on {', '.join(w.repositories)}"
        for w in summary.widening
    ]
    if summary.downgraded:
        lines.append(f"  downgraded to maintain by a human: {len(summary.downgraded)} principals")
    return lines


# Who picked what the target snapshot reads, and why (ADR-055).
def target_reads_story(planned: PlannedTargetReads) -> list[str]:
    summary = planned.plan.summary
    lines = [f"Target reads: {_by(planned.source, 'Target Supervisor', planned.reason)}"
             f"{f' says: {_cut(summary)}' if summary else ''}"]  # fmt: skip
    required = {c.skill for c in planned.evidence.candidates if c.required}
    for pick in planned.plan.picks:
        verb = "read" if pick.read else "skip"
        mark = " (required)" if pick.skill in required else ""
        lines.append(f"  {verb} {pick.skill}{mark}: {_cut(pick.reason)}")
    return lines


def target_snapshot_story(snapshot: TargetSnapshot) -> list[str]:
    found = ", ".join(f"{n} {entity}" for entity, n in snapshot.counts.items()) or "nothing"
    lines = [f"Target snapshot (rule): {found}."]
    if snapshot.artifact is not None:
        lines.append(f"  snapshot: {snapshot.artifact.key} ({snapshot.artifact.records} objects)")
    return lines


# What the reconciler found: each class counted, then what asks a human and what is only noted
# (ADR-056).
SHOWN_NOTES = 5


def reconcile_story(summary: ReconcileSummary) -> list[str]:
    counts = ", ".join(f"{n} {kind}" for kind, n in summary.counts.items()) or "nothing desired"
    lines = [f"Reconcile (rule): {counts}."]
    lines += [
        f"  {i.classification} {i.label}: {_cut(i.detail or '')} (default {i.default})"
        for i in summary.asks
    ]
    lines += [f"  {i.classification} {i.label}: {_cut(i.detail or '')}" for i in summary.noted]
    lines += [f"  note: {_cut(note)}" for note in summary.notes[:SHOWN_NOTES]]
    if len(summary.notes) > SHOWN_NOTES:
        lines.append(f"  and {len(summary.notes) - SHOWN_NOTES} more notes")
    return lines


# The plan's operations per level, and what a human's answer dropped (ADR-057).
def org_dag_story(summary: OrgDagSummary) -> list[str]:
    total = sum(summary.levels.values())
    levels = ", ".join(f"{level} {n}" for level, n in summary.levels.items()) or "none"
    lines = [f"Org DAG (rule): {total} operations: {levels}.", f"  plan: {summary.artifact.key}"]
    lines += [f"  dropped {d.kind} {d.entity} {d.target}: {_cut(d.why)}" for d in summary.dropped]
    lines += [f"  note: {_cut(note)}" for note in summary.notes]
    return lines


# Each repository's lane and why, each wave and its window, and the Plan Reviewer's findings
# (ADR-058).
def waves_story(summary: WavesSummary) -> list[str]:
    repo_waves = {r.wave for r in summary.repositories}
    lines = [f"Waves (rule): {len(summary.repositories)} repositories in {len(repo_waves)} waves "
             "after the org-level wave 0."]  # fmt: skip
    for r in summary.repositories:
        counts = (f"{r.native} native, {r.emulated} emulated, {r.gap} gap, {r.pending} pending, "
                  f"{r.decisions} decisions")  # fmt: skip
        lines.append(f"  {r.lane} {r.repository} -> {r.target} (wave {r.wave}): "
                     f"{_cut(r.why)} [{counts}]")  # fmt: skip
    for wave in summary.waves:
        w = wave.window
        repos = f", {len(wave.repositories)} repositories" if wave.repositories else ""
        window = f"{w.weekday} {w.start} for {w.hours} hours {w.timezone} ({w.source})"
        lines.append(f"  wave {wave.number}: {wave.operations} operations{repos}, window {window}")
    lines += [f"  finding {f.kind}: {_cut(f.detail)}" for f in summary.findings]
    return lines


# What every write would do, each blocked operation and conflict with why, and the manifest
# a human approves next (ADR-059).
def dry_run_story(summary: DryRunSummary) -> list[str]:
    would = ", ".join(f"{n} {kind}" for kind, n in summary.would.items()) or "nothing"
    lines = [f"Dry run (rule): {summary.operations} operations: {would}.",
             f"  results: {summary.artifact.key}"]  # fmt: skip
    for r in (*summary.blocked, *summary.conflicts):
        lines.append(f"  {r.would} {r.kind} {r.entity} {r.target}: {_cut(r.detail or 'no detail')}")
    if summary.manifest_hash:
        lines.append(f"  plan manifest {summary.manifest_hash}, unapproved")
    return lines


# What the review found, by severity, and who found it: a rule or the Plan Reviewer (ADR-061).
def review_story(review: PlanReviewResult) -> list[str]:
    by = Counter(f.severity for f in review.findings)
    counts = ", ".join(f"{by[s]} {s}" for s in ("high", "medium", "low") if by[s]) or "nothing"
    agent = ("Plan Reviewer (AI) added to the rules" if review.source == "agent"
             else f"Plan Reviewer fallback, rules only ({review.reason})")  # fmt: skip
    lines = [f"Plan review: {counts}. {agent}."]
    for f in review.findings:
        who = "rule" if f.source == "rule" else "AI"
        lines.append(f"  {f.severity} {f.domain} ({who}) {f.id}: {_cut(f.issue)}")
    if review.must_acknowledge():
        lines.append(f"  approvers must acknowledge: {', '.join(review.must_acknowledge())}")
    return lines


# The sealed plan, what changed since the last approved plan, and who must approve (ADR-060).
def seal_story(sealed: SealedPlan) -> list[str]:
    if sealed.manifest_hash is None:
        return ["Plan (rule): nothing to write, so nothing to approve."]
    d = sealed.diff
    since = (f"since {d.against}: {len(d.added)} added, {len(d.removed)} removed, "
             f"{len(d.changed)} changed, {d.unchanged} unchanged" if d.against
             else "the first plan for this source and target")  # fmt: skip
    need = sealed.approvals_required
    who = f"{need} approver{'s' if need > 1 else ''}"
    lines = [f"Plan (rule): {sealed.operations} writes sealed in {sealed.manifest_hash}, {since}."]
    if sealed.summary is not None:
        s, st = sealed.summary, sealed.summary.status
        lanes = ", ".join(f"{n} {lane}" for lane, n in s.lanes.items()) or "none"
        lines.append(f"  levels {', '.join(f'L{n}' for n in s.levels)}; {s.waves} waves; "
                     f"lanes {lanes}; {s.human_decisions} human decisions; "
                     f"{s.checklist_blocking} blocking checklist items")  # fmt: skip
        lines.append(f"  ready {st['ready']}, pending {st['pending']}, kept {st['kept']}, "
                     f"blocked {st['blocked']}, human {st['human']}")  # fmt: skip
    return [*lines, f"  waiting for {who} who did not start the run"]


def approval_story(approval: PlanApproval) -> list[str]:
    lines = [f"  {a.by} chose {a.choice}{f': {_cut(a.reason)}' if a.reason else ''}"
             for a in approval.answers]  # fmt: skip
    approved = approval.outcome == "approved"
    head = ("Plan approved (human): the gateway may now run its writes." if approved
            else "Plan sent back (human): the run stops; a new plan needs approval.")  # fmt: skip
    return [head, *lines]


def result_story(result: DomainResult) -> list[str]:
    lines = [
        f"Discovered {result.domain}: {result.sets} sets, {result.records} records, "
        f"{len(result.failures)} failures, {len(result.skipped)} skipped."
    ]
    # Items no rule mapped wait for the Mapping Agent; a failed one is a bug in the map (ADR-051).
    if result.unmapped or result.mapping_failed:
        lines.append(
            f"  mapping queue: {result.unmapped} unmapped (for the Mapping Agent), "
            f"{result.mapping_failed} mapping_failed (a bug in the map)."
        )
    return lines
