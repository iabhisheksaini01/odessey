from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from urmp_contracts.checklist import PlannedQuestion
from urmp_contracts.discovery import (
    DomainTask,
    EntityExtractionPlan,
    EntityInvocation,
    ExtractionMode,
    PlanSource,
    RunInput,
    Scope,
    SkippedSkill,
    invocation_id,
)
from urmp_contracts.errors import ConfigError
from urmp_contracts.modes import ModeCandidate, ModeEvidence, ModeProposal
from urmp_contracts.skill_pack import SkillPack
from urmp_contracts.skills import Skill

from urmp_control.agents.catalog import catalog_entry
from urmp_control.agents.domain_supervisor import DOMAIN_SUPERVISOR
from urmp_control.engines.extraction_modes import (
    HEAVIEST_FIRST,
    MODES,
    allowed_modes,
    choose_mode,
)

# The discovery plans (ADR-035). The org plan is built in org_plan from the domain catalog
# (doc 10, 7.2; ADR-045). A domain's plan lists its candidates, then takes each one's mode from
# the domain supervisor's pick as the volume rule judges it (doc 10, 7.1; ADR-044).
ORG_SUPERVISOR = "org_supervisor"


def _fallback_reason(agent: str) -> str:
    entry = catalog_entry(agent)
    return f"{agent} is {entry.status}: {entry.fallback}"


def _task_skill(pack: SkillPack, task: DomainTask, ref: str) -> Skill:
    skill = pack.skills.get(ref)
    if skill is None:
        raise ConfigError(f"{pack.ref} has no skill {ref}")
    front = skill.front_matter
    if front.domain != task.domain:
        raise ConfigError(f"{ref} is a {front.domain} skill, not {task.domain}")
    return skill


# A skill with an extractor runs on its declared inputs only, so scopes that differ elsewhere
# do not extract the same records twice. A skill without one gets the whole scope.
def _scopes(skill: Skill, run: RunInput) -> list[Scope]:
    inputs = skill.extractor.inputs if skill.extractor is not None else None
    found: dict[str, Scope] = {}
    for scope in run.scopes:
        if inputs is None:
            narrowed = dict(scope)
        elif set(inputs) <= set(scope):
            narrowed = {name: scope[name] for name in inputs}
        else:
            continue
        found.setdefault(invocation_id(skill.ref, narrowed), narrowed)
    return list(found.values())


def _skip_reason(skill: Skill) -> str | None:
    if skill.front_matter.canonical is None:
        return "the skill declares no canonical records"
    if not skill.modes():
        return "the skill declares bulk mode, but no extractor call names a bulk tool"
    return None


# One skill run in one scope, before its mode is chosen.
@dataclass(frozen=True, slots=True)
class Candidate:
    skill: Skill
    scope: Scope
    invocation_id: str


def domain_candidates(
    pack: SkillPack, task: DomainTask, run: RunInput
) -> tuple[list[Candidate], list[SkippedSkill]]:
    candidates: list[Candidate] = []
    skipped: list[SkippedSkill] = []
    for ref in task.skills:
        skill = _task_skill(pack, task, ref)
        if skill.front_matter.asks_only():
            continue
        if skill.front_matter.extract_mode is None:
            raise ConfigError(f"{ref} is not a source skill")
        reason = _skip_reason(skill)
        scopes = _scopes(skill, run) if reason is None else []
        if reason is None and not scopes:
            inputs = skill.extractor.inputs if skill.extractor is not None else ()
            reason = f"no run scope holds {', '.join(inputs)}"
        if reason is not None:
            skipped.append(SkippedSkill(skill=ref, reason=reason))
            continue
        candidates += [Candidate(skill, s, invocation_id(ref, s)) for s in scopes]
    return candidates, skipped


def _declared(skill: Skill) -> ExtractionMode:
    mode = skill.front_matter.extract_mode
    if mode is None:
        raise ConfigError(f"{skill.ref} is not a source skill")
    return MODES[mode]


# What the domain supervisor sees: modes, counts and limits, never the scopes' source names.
def mode_evidence(
    run: RunInput,
    domain: str,
    candidates: Sequence[Candidate],
    counts: Mapping[str, int | None],
) -> ModeEvidence:
    rows = []
    for c in candidates:
        front = c.skill.front_matter
        volume = front.volume
        rows.append(
            ModeCandidate(
                invocation_id=c.invocation_id,
                skill=c.skill.ref,
                declared=_declared(c.skill),
                supported=tuple(MODES[m] for m in HEAVIEST_FIRST if m in c.skill.modes()),
                volume=counts.get(c.invocation_id),
                agentic_max=volume.agentic_max if volume else None,
                inline_max=volume.inline_max if volume else None,
                volume_hint=front.volume_hint,
            )
        )
    return ModeEvidence.model_validate(
        {"tenant": run.tenant, "run_id": run.run_id, "domain": domain, "candidates": rows}
    )


# A choice is left to the supervisor only where the skill and the volume allow more than one
# mode; the rule decides the rest (deterministic first).
def has_choice(candidate: Candidate, count: int | None) -> bool:
    return len(allowed_modes(candidate.skill, count)) > 1


# Every checklist question of the domain's skills: a skill of questions alone is asked, not run
# (doc 10, 7.4; ADR-049).
def domain_questions(pack: SkillPack, task: DomainTask) -> list[PlannedQuestion]:
    return [
        PlannedQuestion(skill=ref, question=question)
        for ref in task.skills
        for question in _task_skill(pack, task, ref).front_matter.checklist
    ]


@dataclass(frozen=True, slots=True)
class PlanOrigin:
    source: PlanSource
    reason: str | None = None


def extraction_plan(
    pack: SkillPack,
    run: RunInput,
    domain: str,
    planned: tuple[Sequence[Candidate], Sequence[SkippedSkill]],
    counts: Mapping[str, int | None],
    proposal: ModeProposal | None,
    origin: PlanOrigin,
    questions: Sequence[PlannedQuestion] = (),
) -> EntityExtractionPlan:
    candidates, skipped = planned
    invocations = []
    for c in candidates:
        pick = proposal.pick(c.invocation_id) if proposal is not None else None
        count = counts.get(c.invocation_id)
        choice = choose_mode(
            c.skill, pick.mode if pick else None, count, pick.reason if pick else None
        )
        invocations.append(
            EntityInvocation(
                tenant=run.tenant,
                run_id=run.run_id,
                pack=pack.ref,
                skill=c.skill.ref,
                mode=choice.mode,
                scope=c.scope,
                invocation_id=c.invocation_id,
                volume=count,
                mode_source=choice.source,
                mode_reason=choice.reason,
            )
        )
    return EntityExtractionPlan.model_validate(
        {
            "domain": domain,
            "source": origin.source,
            "reason": origin.reason,
            "invocations": invocations,
            "skipped": skipped,
            "questions": questions,
        }
    )


# Each skill in the mode it declares, with no counts: the plan when nothing was probed.
def default_extraction_plan(
    pack: SkillPack, task: DomainTask, run: RunInput
) -> EntityExtractionPlan:
    origin = PlanOrigin("fallback", _fallback_reason(DOMAIN_SUPERVISOR))
    planned = domain_candidates(pack, task, run)
    questions = domain_questions(pack, task)
    return extraction_plan(pack, run, task.domain, planned, {}, None, origin, questions)
