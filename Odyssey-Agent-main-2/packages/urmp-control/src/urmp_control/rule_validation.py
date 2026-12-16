from collections.abc import Sequence

from pydantic import JsonValue
from urmp_contracts.canonical.entity import Lowering
from urmp_contracts.envelopes import CallerContext, Role
from urmp_contracts.ids import make_operation_id
from urmp_contracts.org_dag import PlannedOp
from urmp_contracts.reconcile import RULESET
from urmp_contracts.rule_scenarios import SandboxStep, StepOutcome
from urmp_contracts.rules import RuleVersion

from urmp_control.engines.desired import GitHubMaps, Records, desired_state
from urmp_control.engines.mapping.engine import MapContext
from urmp_control.engines.sandbox import SandboxPlace, ScenarioError
from urmp_control.gateway_client import GatewaySessions, raise_if_retryable
from urmp_control.plan_args import ArgsUnavailableError, PlanFacts, plan_args

# Running a learned rule's scenario in the sandbox org (doc 10, 11.3; ADR-065). The rule is
# lowered by the pack's GitHub maps, as the migration lowers it, then applied to a fresh sandbox
# repository; every step goes through the gateway as the sandbox principal, under the sealed
# sandbox manifest.
SANDBOX_VALIDATOR = "sandbox:rule-validator"


# The maps gave no single ruleset for the form; notes are the maps' reasons about the form.
class LoweringError(ScenarioError):
    def __init__(self, count: int, notes: str) -> None:
        super().__init__(f"the rule lowers to {count} rulesets, not one ({notes or 'no notes'})")
        self.notes = notes


SANDBOX_PROJECT = "urmp-sandbox"
REPOSITORY_ID = "sandbox:repo"


def sandbox_caller(
    tenant: str, run_id: str, *, manifest_hash: str, operation_id: str
) -> CallerContext:
    return CallerContext(
        run_id=run_id, tenant=tenant, principal=SANDBOX_VALIDATOR, role=Role.EXECUTE,
        manifest_hash=manifest_hash, operation_id=operation_id,
    )  # fmt: skip


# A form as a record of the sandbox repository: where it applies is the sandbox's, and what the
# item's maps used to emit takes the sandbox defaults (blocking, the default branch).
def form_record(
    form: JsonValue, lowering: Lowering, place: SandboxPlace, name: str
) -> dict[str, JsonValue]:
    if not isinstance(form, dict) or not isinstance(form.get("entity"), str):
        raise ScenarioError(f"{name} has no form to apply")
    record: dict[str, JsonValue] = {
        **form,
        "id": f"sandbox:{name}",
        "scope": {"kind": "repository", "project": SANDBOX_PROJECT, "repository": place.repo},
        "enforcement": "blocking",
        "lowering": lowering.value,
    }
    if record["entity"] == "policy":
        record.setdefault("ref_pattern", "~default_branch")
    return record


def sandbox_record(rule: RuleVersion, place: SandboxPlace) -> dict[str, JsonValue]:
    name = f"{rule.rule_id}@{rule.version}"
    return form_record(rule.emit.get("proposed_ir"), rule.lowering, place, name)


# The ruleset write the migration's lowering makes of the rule, for the sandbox repository.
def lower_for_sandbox(
    rule: RuleVersion, place: SandboxPlace, maps: GitHubMaps, pack_version: str
) -> dict[str, JsonValue]:
    return lower_record(sandbox_record(rule, place), place, maps, pack_version)


# The ruleset rule types the pack's GitHub policy map can emit.
def ruleset_types(maps: GitHubMaps) -> frozenset[str]:
    found = set()
    for rule in maps.policy.rules:
        emitted = rule.emit.get("rules")
        for entry in emitted if isinstance(emitted, list) else []:
            kind = entry.get("type") if isinstance(entry, dict) else None
            if isinstance(kind, str):
                found.add(kind)
    return frozenset(found)


# The form fields the policy map reads to emit a ruleset rule of this type, for an entity: what
# a proposal must carry to get it, as the maps themselves say.
def feature_fields(maps: GitHubMaps, feature: str, entity: str) -> list[str]:
    fields: set[str] = set()
    for rule in maps.policy.rules:
        emitted = rule.emit.get("rules")
        types = {e.get("type") for e in emitted if isinstance(e, dict)} if (
            isinstance(emitted, list)
        ) else set()  # fmt: skip
        if feature not in types or rule.match.get("entity", entity) != entity:
            continue
        fields |= {key.removeprefix("$.") for key in rule.match if key != "entity"}
    return sorted(fields)


# The maps' notes about the form; those about the stand-in repository record are not news.
def _form_notes(notes: Sequence[str]) -> str:
    return "; ".join(
        note.split(": ", 1)[-1] for note in notes if not note.startswith(f"{REPOSITORY_ID}:")
    )


# Why a proposed form does not give the GitHub ruleset rule it claims (ADR-065): the Mapping
# Agent's proposal is sent back with the maps' own reason, before a human or the sandbox sees
# it. None when it does, or when the claimed feature is not a ruleset rule.
def claimed_feature_problem(
    form: JsonValue, lowering: Lowering, feature: str, maps: GitHubMaps, pack_version: str
) -> str | None:
    if feature not in ruleset_types(maps):
        return None
    place = SandboxPlace(org="probe", repo="urmp-probe")
    entity = form.get("entity") if isinstance(form, dict) else None
    fields = feature_fields(maps, feature, entity if isinstance(entity, str) else "")
    needs = f"; GitHub's {feature} comes from {', '.join(fields)}" if fields else ""
    try:
        lowered = lower_record(form_record(form, lowering, place, "proposal"), place, maps,
                               pack_version)  # fmt: skip
    except LoweringError as error:
        why = f" ({error.notes})" if error.notes else ""
        return f"proposed_ir gives no {feature} rule on GitHub{why}{needs}"
    rules = lowered.get("rules")
    types = sorted({str(r.get("type")) for r in rules if isinstance(r, dict)}) if (
        isinstance(rules, list)
    ) else []  # fmt: skip
    if feature not in types:
        return f"proposed_ir gives {', '.join(types) or 'no rule'} on GitHub, not {feature}{needs}"
    return None


def lower_record(
    record: dict[str, JsonValue], place: SandboxPlace, maps: GitHubMaps, pack_version: str
) -> dict[str, JsonValue]:
    repository: dict[str, JsonValue] = {"id": REPOSITORY_ID, "project": SANDBOX_PROJECT,
                                        "name": place.repo}  # fmt: skip
    records = Records(repositories=[repository], policies=[record])
    # A rule under test is applied as it is, a required check too (ADR-072).
    desired = desired_state(records, maps, MapContext(pack_version, {}), status_checks="enforce")
    rulesets = [o for o in desired.objects if o.entity == RULESET]
    if len(rulesets) != 1:
        notes = _form_notes(desired.notes)
        raise LoweringError(len(rulesets), notes)
    op = PlannedOp(
        operation_id=make_operation_id(run_id="run_sandbox", target_entity=place.repo,
                                       action="lower"),
        kind="create", entity=RULESET, target=place.repo, level=5, order=0,
        item=rulesets[0].item,
    )  # fmt: skip
    try:
        args = plan_args("github.rulesets.put", op, PlanFacts(org=place.org))
    except ArgsUnavailableError as error:
        raise ScenarioError(f"the lowered ruleset cannot be applied: {error}") from None
    return args.model_dump(mode="json")


def _observed(step: SandboxStep, data: JsonValue) -> dict[str, JsonValue]:
    if step.tool == "github.rulesets.put":
        return {"outcome": "applied"}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if k in ("outcome", "status", "detail") and v is not None}


async def _run_step(
    sessions: GatewaySessions, tenant: str, run_id: str, manifest_hash: str, step: SandboxStep
) -> StepOutcome:
    caller = sandbox_caller(tenant, run_id, manifest_hash=manifest_hash,
                            operation_id=step.operation_id)  # fmt: skip
    async with sessions.session(caller) as tools:
        body = await tools.call(step.tool, dict(step.args))
    raise_if_retryable(step.tool, body)
    if body.get("status") == "error":
        error = body.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        message = error.get("message") if isinstance(error, dict) else None
        return StepOutcome(operation_id=step.operation_id, error=f"{code}: {message}"[:500])
    return StepOutcome(operation_id=step.operation_id, observed=_observed(step, body.get("data")))


# Steps run in order. A failed setup step skips the cases; a failed case step skips the rest of
# its case. Teardown always runs, so a sandbox repository never outlives its validation.
async def run_steps(
    sessions: GatewaySessions,
    tenant: str,
    run_id: str,
    manifest_hash: str,
    steps: Sequence[SandboxStep],
) -> list[StepOutcome]:
    outcomes: list[StepOutcome] = []
    setup_failed = False
    failed_cases: set[str] = set()
    for step in steps:
        if step.phase != "teardown" and (setup_failed or (step.case in failed_cases)):
            continue
        outcome = await _run_step(sessions, tenant, run_id, manifest_hash, step)
        outcomes.append(outcome)
        if outcome.error is not None:
            if step.phase == "setup":
                setup_failed = True
            elif step.case is not None:
                failed_cases.add(step.case)
    return outcomes
