from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import FieldChange, Precondition, Role, ToolErrorCode, WouldResult
from urmp_contracts.tools.github import (
    RulesetPresence,
    RulesetRef,
    RulesetState,
)

from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.scope import Scope
from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.github.listing import listed, org_path, repo_path
from urmp_gateway.toolboxes.github.teams import team_ids
from urmp_gateway.toolboxes.github.writes import (
    TEAM,
    pending,
    plan_create,
    plan_delete,
    plan_update,
    ref,
    resolved,
)
from urmp_gateway.toolboxes.records import json_object, provider_record

# Rulesets by name, in a repository or the organization (doc 10, 10.3; ADR-059). A bypass team is
# named by slug; GitHub wants its id, which the write looks up, since the team may be created
# earlier in the same plan.
ORG_SCOPE = "org"
COMPARED = ("target", "enforcement", "conditions", "rules", "bypass_teams", "pull_request_bypass")


def ruleset_scope(args: RulesetRef | RulesetState) -> Scope:
    return Scope(provider="github", org=args.org)


def ruleset_key(args: RulesetRef | RulesetState) -> tuple[str, ...]:
    return (args.org, args.scope, args.name)


def _base(org: str, scope: str) -> str:
    return org_path(org, "rulesets") if scope == ORG_SCOPE else repo_path(org, scope, "rulesets")


async def _find(ctx: ToolContext, org: str, scope: str, name: str) -> dict[str, JsonValue] | None:
    base = _base(org, scope)
    params = {} if scope == ORG_SCOPE else {"includes_parents": "false"}
    try:
        summaries = await listed(ctx, base, params)
    except GatewayError as error:
        if error.code is not ToolErrorCode.NOT_FOUND:
            raise
        return None
    match = next((s for s in summaries if s.get("name") == name), None)
    if match is None:
        return None
    where = f"{base}/{match.get('id')}"
    return json_object((await ctx.github.get(where)).json(), where)


async def get_ruleset_fn(ctx: ToolContext, args: RulesetRef) -> RulesetState:
    found = await _find(ctx, args.org, args.scope, args.name)
    if found is None:
        raise GatewayError(ToolErrorCode.NOT_FOUND, f"no ruleset {args.name} in {args.scope}")
    by_id = {number: slug for slug, number in (await team_ids(ctx, args.org)).items()}
    actors = found.get("bypass_actors")
    teams: list[JsonValue] = []
    on_merge: list[JsonValue] = []
    for actor in actors if isinstance(actors, list) else []:
        if not isinstance(actor, dict) or actor.get("actor_type") != "Team":
            continue
        number = actor.get("actor_id")
        if isinstance(number, int) and number in by_id:
            teams.append(by_id[number])
            if actor.get("bypass_mode") == "pull_request":
                on_merge.append(by_id[number])
    teams.sort(key=str)
    on_merge.sort(key=str)
    fields: dict[str, JsonValue] = {
        "org": args.org, "scope": args.scope, "name": args.name, "target": found.get("target"),
        "enforcement": found.get("enforcement"), "conditions": found.get("conditions") or {},
        "rules": found.get("rules") or [], "bypass_teams": teams,
        "pull_request_bypass": on_merge,
    }  # fmt: skip
    return provider_record(RulesetState, fields, _base(args.org, args.scope))


def ruleset_body(args: RulesetState) -> dict[str, JsonValue]:
    rules: list[JsonValue] = [r.model_dump(mode="json", exclude_none=True) for r in args.rules]
    actors: list[JsonValue] = [
        {
            "actor_id": ref(TEAM, team),
            "actor_type": "Team",
            "bypass_mode": "pull_request" if team in args.pull_request_bypass else "always",
        }
        for team in args.bypass_teams
    ]
    return {"name": args.name, "target": args.target, "enforcement": args.enforcement,
            "conditions": args.conditions, "rules": rules, "bypass_actors": actors}  # fmt: skip


def _sent(args: RulesetState, ids: dict[str, int]) -> dict[str, JsonValue]:
    body = ruleset_body(args)
    by_ref: dict[str, JsonValue] = {ref(TEAM, slug): number for slug, number in ids.items()}
    actors = body["bypass_actors"]
    body["bypass_actors"] = [
        {**actor, "actor_id": resolved(actor.get("actor_id"), by_ref)}
        for actor in actors if isinstance(actor, dict)
    ] if isinstance(actors, list) else actors  # fmt: skip
    return body


async def _waits(ctx: ToolContext, args: RulesetState, ids: dict[str, int]) -> list[Precondition]:
    waits = [pending("bypass team exists", f"{team} is created earlier in the plan")
             for team in args.bypass_teams if team not in ids]  # fmt: skip
    if args.scope != ORG_SCOPE:
        try:
            await ctx.github.get(repo_path(args.org, args.scope))
        except GatewayError as error:
            if error.code is not ToolErrorCode.NOT_FOUND:
                raise
            waits.append(pending("repository exists", f"{args.scope} is imported earlier"))
    return waits


async def plan_ruleset(ctx: ToolContext, args: RulesetState) -> WouldResult:
    tool_name = "github.rulesets.put"
    ids = await team_ids(ctx, args.org)
    waits = await _waits(ctx, args, ids)
    found = await _find(ctx, args.org, args.scope, args.name) if not waits else None
    if found is None:
        return plan_create(
            tool_name, "POST", _base(args.org, args.scope), ruleset_body(args), waits
        )
    current = await get_ruleset_fn(ctx, RulesetRef(org=args.org, scope=args.scope, name=args.name))
    now, wanted = current.model_dump(mode="json"), args.model_dump(mode="json")
    diff = [FieldChange(path=f, current=now[f], proposed=wanted[f])
            for f in COMPARED if now[f] != wanted[f]]  # fmt: skip
    where = f"{_base(args.org, args.scope)}/{found.get('id')}"
    return plan_update(tool_name, "PUT", where, ruleset_body(args), now, diff)


async def put_ruleset_fn(ctx: ToolContext, args: RulesetState) -> RulesetState:
    ids = await team_ids(ctx, args.org)
    missing = [team for team in args.bypass_teams if team not in ids]
    if missing:
        raise GatewayError(ToolErrorCode.PRECONDITION_FAILED,
                           f"bypass teams missing: {', '.join(missing)}")  # fmt: skip
    found = await _find(ctx, args.org, args.scope, args.name)
    base = _base(args.org, args.scope)
    if found is None:
        await ctx.github.post(base, json=_sent(args, ids))
    else:
        await ctx.github.put(f"{base}/{found.get('id')}", json=_sent(args, ids))
    return await get_ruleset_fn(ctx, RulesetRef(org=args.org, scope=args.scope, name=args.name))


async def find_ruleset_fn(ctx: ToolContext, args: RulesetRef) -> RulesetPresence:
    found = await _find(ctx, args.org, args.scope, args.name)
    return RulesetPresence(org=args.org, scope=args.scope, name=args.name, exists=found is not None)


async def plan_delete_ruleset(ctx: ToolContext, args: RulesetRef) -> WouldResult:
    found = await _find(ctx, args.org, args.scope, args.name)
    path = (
        f"{_base(args.org, args.scope)}/{found.get('id')}" if found else _base(args.org, args.scope)
    )
    current: dict[str, JsonValue] | None = {"name": args.name, "exists": True} if found else None
    return plan_delete("github.rulesets.delete", path, current)


async def delete_ruleset_fn(ctx: ToolContext, args: RulesetRef) -> RulesetPresence:
    found = await _find(ctx, args.org, args.scope, args.name)
    if found is not None:
        await ctx.github.delete(f"{_base(args.org, args.scope)}/{found.get('id')}")
    return await find_ruleset_fn(ctx, args)


get_ruleset = tool(
    name="github.rulesets.get",
    description="Gets one ruleset by name in a repository or the organization ('org'), with "
    "its rules and bypass teams.",
    domain=Domain.CODE, role=Role.READ, input_model=RulesetRef, output_model=RulesetState,
    endpoint_class="github.rest.read", scope=ruleset_scope,
)(get_ruleset_fn)  # fmt: skip

put_ruleset = tool(
    name="github.rulesets.put",
    description="Creates or replaces one ruleset by name, with bypass teams named by slug.",
    domain=Domain.CODE, role=Role.EXECUTE, input_model=RulesetState, output_model=RulesetState,
    endpoint_class="github.rest.write", scope=ruleset_scope, natural_key=ruleset_key,
    read_back="github.rulesets.get", dry_run=plan_ruleset, request_body=ruleset_body,
)(put_ruleset_fn)  # fmt: skip

find_ruleset = tool(
    name="github.rulesets.find",
    description="Says whether a ruleset of that name exists in a repository or the organization.",
    domain=Domain.CODE, role=Role.READ, input_model=RulesetRef, output_model=RulesetPresence,
    endpoint_class="github.rest.read", scope=ruleset_scope,
)(find_ruleset_fn)  # fmt: skip

delete_ruleset = tool(
    name="github.rulesets.delete",
    description="Deletes one ruleset by name, when a human chose to replace it.",
    domain=Domain.CODE, role=Role.EXECUTE, input_model=RulesetRef, output_model=RulesetPresence,
    endpoint_class="github.rest.write", scope=ruleset_scope, natural_key=ruleset_key,
    read_back="github.rulesets.find", dry_run=plan_delete_ruleset,
)(delete_ruleset_fn)  # fmt: skip
