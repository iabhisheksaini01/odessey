import argparse
import asyncio
import json
import logging
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

import uvicorn
import yaml
from pydantic import BaseModel, ValidationError
from temporalio.client import WorkflowFailureError, WorkflowHandle, WorkflowUpdateFailedError
from temporalio.exceptions import ApplicationError
from urmp_contracts.catalog import load_catalog
from urmp_contracts.discovery import DiscoveryResult
from urmp_contracts.errors import ConfigError, UrmpError, describe_validation_error
from urmp_contracts.human import (
    Abort,
    AnswerChecklist,
    AnswerDecision,
    ApprovePlan,
    Pause,
    Resume,
)
from urmp_contracts.rule_validation import ApproveRuleVersion, ApproveScenario
from urmp_contracts.rules import RuleRef
from urmp_contracts.settings import Settings, load_settings
from urmp_contracts.skill_pack import SkillPack, load_skill_pack
from urmp_contracts.skills import Skill

from urmp_control.api import build_app
from urmp_control.profile import retarget
from urmp_control.runs import Runs
from urmp_control.temporal.rule_workflow import ValidateRule
from urmp_control.temporal.worker import (
    connect_temporal,
    control_worker,
    discovery_handle,
    promote,
    revalidate,
    run_store,
    seed,
    start_validation,
    validation_handle,
    validation_input,
)
from urmp_control.temporal.workflows import DiscoverPlanOrg

PROG = "urmp-control"


# The target provider's skills by entity: their conflict and source options explain decisions.
def target_skills(pack: SkillPack, settings: Settings) -> dict[str, Skill]:
    provider = settings.target.provider
    return {s.front_matter.entity: s for s in pack.skills.values()
            if s.front_matter.provider == provider}  # fmt: skip


# The run API for a browser (ADR-079): loopback only, since there is no sign-in yet.
async def run_api(
    settings: Settings, environ: Mapping[str, str], port: int, origins: Sequence[str]
) -> None:
    pack = load_skill_pack(settings.skills.path)
    async with run_store(settings, environ) as (store, execution):
        catalog, skills = load_catalog(pack.root), target_skills(pack, settings)
        runs = await Runs.connect(settings, store, execution, catalog, skills)
        app = build_app(settings, runs, origins)
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="info")
        await uvicorn.Server(config).serve()


async def run_worker(settings: Settings, environ: Mapping[str, str]) -> None:
    async with control_worker(settings, environ):
        await asyncio.Event().wait()


async def run_discovery(settings: Settings, run_id: str, started_by: str) -> str:
    handle = await (await Runs.connect(settings)).start(run_id, started_by)
    result: DiscoveryResult = await handle.result()
    return result.model_dump_json(indent=2)


# Checked here, so a malformed answer or signal never reaches Temporal.
def _message[M: BaseModel](model: type[M], what: str, fields: dict[str, object]) -> M:
    try:
        return model.model_validate(fields)
    except ValidationError as error:
        raise ConfigError(f"invalid {what}: {describe_validation_error(error)}") from None


async def _run(settings: Settings, run_id: str) -> WorkflowHandle[DiscoverPlanOrg, DiscoveryResult]:
    return discovery_handle(await connect_temporal(settings), settings.tenant, run_id)


def _json(models: Sequence[BaseModel]) -> str:
    return json.dumps([m.model_dump(mode="json") for m in models], indent=2)


async def show_pending(settings: Settings, run_id: str) -> str:
    return _json(await (await Runs.connect(settings)).pending(run_id))


# Items a run could not read, still unanswered (ADR-049).
async def show_checklist(settings: Settings, run_id: str) -> str:
    return _json(await (await Runs.connect(settings)).checklist(run_id))


async def answer_item(settings: Settings, run_id: str, answer: AnswerChecklist) -> str:
    ack = await (await Runs.connect(settings)).answer_item(run_id, answer)
    return ack.model_dump_json(indent=2)


# What each step decided and why, as the run tells it (ADR-045).
async def explain(settings: Settings, run_id: str) -> str:
    return "\n".join(await (await Runs.connect(settings)).story(run_id))


async def decide(
    settings: Settings, run_id: str, answer: AnswerDecision, rollback: bool = False
) -> str:
    ack = await (await Runs.connect(settings)).decide(run_id, answer, rollback)
    return ack.model_dump_json(indent=2)


async def execute(
    settings: Settings,
    run_id: str,
    by: str,
    entities: tuple[str, ...],
    targets: tuple[str, ...] = (),
) -> str:
    runs = await Runs.connect(settings)
    workflow_id, manifest_hash = await runs.execute(run_id, by, entities, targets)
    return f"execution {workflow_id} started for {manifest_hash}"


async def show_execution(settings: Settings, run_id: str, rollback: bool = False) -> str:
    found = await (await Runs.connect(settings)).execution(run_id, rollback)
    lines = [*found.story, *(f"waiting: {d.id}: {d.question}" for d in found.waiting)]
    return "\n".join(lines) or "nothing has run yet"


async def roll_back(settings: Settings, run_id: str, by: str, from_level: int, reason: str) -> str:
    handle = await (await Runs.connect(settings)).roll_back(run_id, by, from_level, reason)
    report = await handle.result()
    return report.model_dump_json(indent=2)


# The plan a run waits on, and an approver's answer to it (doc 10, 10.4; ADR-060).
async def show_plan(settings: Settings, run_id: str) -> str:
    found = await (await Runs.connect(settings)).plan(run_id)
    return found.model_dump_json(indent=2) if found else "no plan is waiting for approval"


async def approve_plan(settings: Settings, run_id: str, update: ApprovePlan) -> str:
    ack = await (await Runs.connect(settings)).approve_plan(run_id, update)
    return ack.model_dump_json(indent=2)


# Sandbox validation of learned rules (doc 10, 11.3; ADR-065): start one for a stored rule, show
# the scenario waiting for a rule approver, approve or reject it, and tell what happened.
def _rule_ref(text: str) -> RuleRef:
    rule_id, at, version = text.rpartition("@")
    if not at:
        raise ConfigError(f"invalid rule: {text} names no version; write rule:<id>@<version>")
    return _message(RuleRef, "rule", {"rule_id": rule_id, "version": version})


async def validate_rule(settings: Settings, run_id: str, rule: RuleRef, by: str) -> str:
    pack = load_skill_pack(settings.skills.path).ref
    try:
        task = validation_input(settings, run_id, rule, pack, started_by=by)
    except ValidationError as error:
        raise ConfigError(f"invalid validation: {describe_validation_error(error)}") from None
    client = await connect_temporal(settings)
    handle = await start_validation(client, settings.temporal.control_queue, task)
    return f"validation {handle.id} started for {rule}"


async def show_scenario(settings: Settings, run_id: str) -> str:
    handle = validation_handle(await connect_temporal(settings), settings.tenant, run_id)
    found = await handle.query(ValidateRule.pending_scenario)
    if found is None:
        return "\n".join(await handle.query(ValidateRule.story)) or "no scenario is waiting"
    return found.model_dump_json(indent=2)


async def approve_scenario(settings: Settings, run_id: str, update: ApproveScenario) -> str:
    handle = validation_handle(await connect_temporal(settings), settings.tenant, run_id)
    ack = await handle.execute_update(ValidateRule.approve_scenario, update)
    return ack.model_dump_json(indent=2)


# A validated rule waiting for a rule approver, and the approver's answer (doc 10, 11.4).
async def show_rule(settings: Settings, run_id: str) -> str:
    handle = validation_handle(await connect_temporal(settings), settings.tenant, run_id)
    found = await handle.query(ValidateRule.pending_rule)
    return found.model_dump_json(indent=2) if found else "no rule is waiting for approval"


async def approve_rule(settings: Settings, run_id: str, update: ApproveRuleVersion) -> str:
    handle = validation_handle(await connect_temporal(settings), settings.tenant, run_id)
    ack = await handle.execute_update(ValidateRule.approve_rule, update)
    return ack.model_dump_json(indent=2)


async def promote_rule(settings: Settings, run_id: str, rule: RuleRef, by: str) -> str:
    pack = load_skill_pack(settings.skills.path).ref
    client = await connect_temporal(settings)
    promoted = await promote(client, settings, run_id, rule, pack, by)
    return promoted.model_dump_json(indent=2)


async def revalidate_rule(settings: Settings, run_id: str, rule: RuleRef, by: str) -> str:
    pack = load_skill_pack(settings.skills.path).ref
    again = await revalidate(await connect_temporal(settings), settings, run_id, rule, pack, by)
    return again.model_dump_json(indent=2)


async def seed_rules(settings: Settings, run_id: str, by: str) -> str:
    pack = load_skill_pack(settings.skills.path).ref
    seeded = await seed(await connect_temporal(settings), settings, run_id, pack, by)
    return seeded.model_dump_json(indent=2)


async def show_validation(settings: Settings, run_id: str) -> str:
    handle = validation_handle(await connect_temporal(settings), settings.tenant, run_id)
    return "\n".join(await handle.query(ValidateRule.story))


async def send_signal(settings: Settings, run_id: str, name: str, signal: BaseModel) -> str:
    await (await _run(settings, run_id)).signal(name, signal)
    return f"{name} sent"


def _command(settings: Settings, args: argparse.Namespace) -> str:
    match args.command:
        case "discover":
            return asyncio.run(run_discovery(settings, args.run_id, args.by))
        case "pending":
            return asyncio.run(show_pending(settings, args.run_id))
        case "explain":
            return asyncio.run(explain(settings, args.run_id))
        case "decide":
            fields: dict[str, object] = {
                "decision_id": args.decision, "choice": args.choice, "by": args.by,
                "reason": args.reason,
            }  # fmt: skip
            answer = _message(AnswerDecision, "answer", fields)
            return asyncio.run(decide(settings, args.run_id, answer, args.rollback))
        case "plan":
            return asyncio.run(show_plan(settings, args.run_id))
        case "approve-plan":
            fields = {"manifest_hash": args.manifest, "approver": args.by,
                      "choice": "send_back" if args.send_back else "approve",
                      "reason": args.reason, "acknowledged": args.acknowledge}  # fmt: skip
            update = _message(ApprovePlan, "approval", fields)
            return asyncio.run(approve_plan(settings, args.run_id, update))
        case "validate-rule":
            return asyncio.run(validate_rule(settings, args.run_id, _rule_ref(args.rule), args.by))
        case "scenario":
            return asyncio.run(show_scenario(settings, args.run_id))
        case "approve-scenario":
            ref = _rule_ref(args.rule)
            choice = "reject" if args.reject else "approve"
            fields = {"rule_id": ref.rule_id, "version": ref.version, "by": args.by,
                      "choice": choice, "reason": args.reason}  # fmt: skip
            scenario = _message(ApproveScenario, "approval", fields)
            return asyncio.run(approve_scenario(settings, args.run_id, scenario))
        case "validation":
            return asyncio.run(show_validation(settings, args.run_id))
        case "rule":
            return asyncio.run(show_rule(settings, args.run_id))
        case "seed-rules":
            return asyncio.run(seed_rules(settings, args.run_id, args.by))
        case "promote-rule":
            return asyncio.run(promote_rule(settings, args.run_id, _rule_ref(args.rule), args.by))
        case "execute":
            entities = tuple(args.entity or ())
            targets = tuple(args.target or ())
            return asyncio.run(execute(settings, args.run_id, args.by, entities, targets))
        case "execution":
            return asyncio.run(show_execution(settings, args.run_id, args.rollback))
        case "rollback":
            return asyncio.run(roll_back(settings, args.run_id, args.by, args.from_level,
                                         args.reason))  # fmt: skip
        case "revalidate-rule":
            ref = _rule_ref(args.rule)
            return asyncio.run(revalidate_rule(settings, args.run_id, ref, args.by))
        case "approve-rule":
            ref = _rule_ref(args.rule)
            choice = "reject" if args.reject else "approve"
            fields = {"rule_id": ref.rule_id, "version": ref.version, "by": args.by,
                      "choice": choice, "reason": args.reason}  # fmt: skip
            decision = _message(ApproveRuleVersion, "approval", fields)
            return asyncio.run(approve_rule(settings, args.run_id, decision))
        case "checklist":
            return asyncio.run(show_checklist(settings, args.run_id))
        case "answer":
            fields = {"item_id": args.item, "answer": args.answer, "by": args.by}
            item = _message(AnswerChecklist, "answer", fields)
            return asyncio.run(answer_item(settings, args.run_id, item))
        case "pause" | "resume":
            model = Pause if args.command == "pause" else Resume
            signal: BaseModel = _message(model, "signal", {"by": args.by})
            return asyncio.run(send_signal(settings, args.run_id, args.command, signal))
        case _:
            stop = _message(Abort, "signal", {"reason": args.reason, "by": args.by})
            return asyncio.run(send_signal(settings, args.run_id, "abort", stop))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=PROG)
    commands = parser.add_subparsers(dest="command", required=True)
    retarget_ = commands.add_parser(
        "profile", help="write a profile for another source and target org from this one"
    )
    retarget_.add_argument("--profile", type=Path, required=True, help="the profile to start from")
    retarget_.add_argument("--ado-org-url", required=True, help="https://dev.azure.com/<org>")
    retarget_.add_argument("--github-org", required=True, help="<org> or https://github.com/<org>")
    retarget_.add_argument("--sandbox-org", help="the GitHub org rules are validated in")
    retarget_.add_argument("--tenant", help="the tenant name; kept when left out")
    retarget_.add_argument("--out", type=Path, required=True, help="the new profile; not replaced")
    api = commands.add_parser("api", help="serve the run API on 127.0.0.1 for a browser")
    api.add_argument("--profile", type=Path, required=True)
    api.add_argument("--port", type=int, default=8710)
    api.add_argument(
        "--origin",
        action="append",
        default=[],
        help="a browser origin allowed to call it, e.g. http://localhost:5173",
    )
    worker = commands.add_parser("worker", help="run the control worker on the profile's queue")
    worker.add_argument("--profile", type=Path, required=True)
    # The projects come from the topology decision (doc 10, 6.2; ADR-041), not the command line.
    discover = _run_command(commands, "discover", "run WF1 discovery and print the result")
    _principal(discover, "the principal starting the run, e.g. user:<id>")
    _run_command(commands, "pending", "print the decisions a run waits for")
    _run_command(commands, "explain", "print what each step decided and why")
    decide = _run_command(commands, "decide", "answer a decision")
    decide.add_argument("--decision", required=True)
    decide.add_argument("--choice", required=True)
    decide.add_argument("--reason", help="why, for an option that destroys what exists")
    decide.add_argument("--rollback", action="store_true", help="a decision of the run's rollback")
    _principal(decide, "the approver answering, e.g. user:<id>")
    _run_command(commands, "plan", "print the plan a run waits to have approved")
    approve = _run_command(commands, "approve-plan", "approve a plan, or send it back")
    approve.add_argument("--manifest", required=True, help="the plan manifest's hash")
    approve.add_argument("--send-back", action="store_true", help="send the plan back")
    approve.add_argument("--reason", help="why; required to send a plan back")
    approve.add_argument(
        "--acknowledge", action="append", default=[], metavar="FINDING",
        help="a high finding of the plan review, by id; repeat for each",
    )  # fmt: skip
    _principal(approve, "the approver, who did not start the run, e.g. user:<id>")
    start = _run_command(commands, "validate-rule", "validate a stored rule in the sandbox org")
    start.add_argument("--rule", required=True, help="the rule version, e.g. rule:<id>@1")
    _principal(start, "the operator starting it, e.g. user:<id>")
    _run_command(commands, "scenario", "print the scenario a validation waits to have approved")
    scenario = _run_command(commands, "approve-scenario", "approve a validation's scenario")
    scenario.add_argument("--rule", required=True, help="the rule version, e.g. rule:<id>@1")
    scenario.add_argument("--reject", action="store_true", help="reject the scenario")
    scenario.add_argument("--reason", help="why, when rejecting")
    _principal(scenario, "the rule approver, e.g. user:<id>")
    _run_command(commands, "validation", "print what a validation did and found")
    _run_command(commands, "rule", "print the validated rule waiting for a rule approver")
    sow = _run_command(commands, "seed-rules", "store the pack's seed rules and validate each")
    _principal(sow, "the operator starting it, e.g. user:<id>")
    lift = _run_command(commands, "promote-rule", "promote an approved rule to global scope")
    lift.add_argument("--rule", required=True, help="the rule version, e.g. rule:<id>@1")
    _principal(lift, "the operator opting in, e.g. user:<id>")
    again = _run_command(
        commands, "revalidate-rule", "validate a rejected rule again under a changed pack"
    )
    again.add_argument("--rule", required=True, help="the rejected version, e.g. rule:<id>@1")
    _principal(again, "the operator starting it, e.g. user:<id>")
    run = _run_command(commands, "execute", "execute the run's approved plan, level by level")
    entity = "run only this entity's operations, e.g. identity.team (repeatable)"
    run.add_argument("--entity", action="append", help=entity)
    named = "run only operations on this target, e.g. a repository name (repeatable)"
    run.add_argument("--target", action="append", help=named)
    _principal(run, "the operator starting it, e.g. user:<id>")
    shown = _run_command(commands, "execution", "print what an execution did and what it waits for")
    shown.add_argument("--rollback", action="store_true", help="the run's rollback instead")
    undo = _run_command(commands, "rollback", "undo what the run's execution created")
    undo.add_argument("--from-level", type=int, default=0, help="keep the levels below this one")
    undo.add_argument("--reason", required=True, help="why, recorded on the rollback")
    _principal(undo, "an approver of the tenant, e.g. user:<id>")
    ruling = _run_command(commands, "approve-rule", "approve or reject a validated rule")
    ruling.add_argument("--rule", required=True, help="the rule version, e.g. rule:<id>@1")
    ruling.add_argument("--reject", action="store_true", help="reject the rule")
    ruling.add_argument("--reason", help="why; required to reject")
    _principal(ruling, "a rule approver who did not approve its scenario, e.g. user:<id>")
    _run_command(commands, "checklist", "print the checklist items a run left unanswered")
    answer = _run_command(commands, "answer", "answer a checklist item")
    answer.add_argument("--item", required=True)
    answer.add_argument("--answer", required=True)
    _principal(answer, "the operator answering, e.g. user:<id>")
    for name in ("pause", "resume"):
        _principal(_run_command(commands, name, f"{name} a run"), "the operator sending it")
    abort = _run_command(commands, "abort", "abort a run")
    abort.add_argument("--reason", required=True)
    _principal(abort, "the operator sending it")
    return parser


def _run_command(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]", name: str, text: str
) -> argparse.ArgumentParser:
    command = commands.add_parser(name, help=text)
    command.add_argument("--profile", type=Path, required=True)
    command.add_argument("--run-id", required=True)
    return command


def _principal(command: argparse.ArgumentParser, text: str) -> None:
    command.add_argument("--as", dest="by", required=True, help=text)


# Doc 10, a client's orgs (ADR-073): the new profile is written once and checked as the platform
# loads it; one that does not load is removed.
def _write_profile(args: argparse.Namespace) -> int:
    out: Path = args.out
    try:
        if out.exists():
            raise ConfigError(f"{out} exists; choose another file")
        raw = yaml.safe_load(args.profile.read_text(encoding="utf-8"))
        made = retarget(raw, args.ado_org_url, args.github_org, args.sandbox_org, args.tenant)
        out.write_text(yaml.safe_dump(made, sort_keys=False), encoding="utf-8")
        try:
            load_settings(out, os.environ)
        except UrmpError:
            out.unlink()
            raise
    except (UrmpError, OSError) as error:
        print(f"{PROG}: {error}", file=sys.stderr)
        return 1
    print(f"{PROG}: wrote {out} for {made['source']['org_url']} -> {made['target']['org']}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if args.command == "profile":
        return _write_profile(args)
    try:
        settings = load_settings(args.profile, os.environ)
        if args.command == "worker":
            asyncio.run(run_worker(settings, os.environ))
        elif args.command == "api":
            asyncio.run(run_api(settings, os.environ, args.port, args.origin))
        else:
            print(_command(settings, args))
    except UrmpError as error:
        print(f"{PROG}: {error}", file=sys.stderr)
        return 1
    except WorkflowUpdateFailedError as refused:
        cause = refused.cause
        text = f"{cause.type}: {cause.message}" if isinstance(cause, ApplicationError) else cause
        print(f"{PROG}: update refused: {text}", file=sys.stderr)
        return 1
    except WorkflowFailureError as failure:
        print(f"{PROG}: discovery failed: {failure.cause}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
