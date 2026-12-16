from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role
from urmp_contracts.tools.github import OrgNameArgs, TargetRuleset, TargetRulesets

from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.github.listing import listed, org_path, repo_path
from urmp_gateway.toolboxes.github.orgs import org_scope
from urmp_gateway.toolboxes.github.repos import org_repos
from urmp_gateway.toolboxes.records import json_object, provider_record

# The target organization's rulesets (doc 10, 9.1; ADR-055): its own, then each repository's own.
# A list returns no rules, so each ruleset is read once more for them.


async def _detail(
    ctx: ToolContext, path: str, summary: dict[str, JsonValue], repository: str | None
) -> TargetRuleset:
    where = f"{path}/{summary.get('id')}"
    body = json_object((await ctx.github.get(where)).json(), where)
    fields = {
        name: body.get(name)
        for name in ("id", "name", "source_type", "target", "enforcement", "conditions")
    }
    fields |= {
        "repository": repository,
        "rules": body.get("rules") or [],
        "bypass_actors": body.get("bypass_actors") or [],
    }
    return provider_record(TargetRuleset, fields, where)


async def list_rulesets_fn(ctx: ToolContext, args: OrgNameArgs) -> TargetRulesets:
    path = org_path(args.org, "rulesets")
    found = [await _detail(ctx, path, item, None) for item in await listed(ctx, path)]
    for repo in await org_repos(ctx, args.org):
        name = repo.get("name")
        if not isinstance(name, str):
            continue
        own = repo_path(args.org, name, "rulesets")
        for item in await listed(ctx, own, {"includes_parents": "false"}):
            found.append(await _detail(ctx, own, item, name))
    return TargetRulesets(items=tuple(found))


list_rulesets = tool(
    name="github.rulesets.list",
    description="Lists an organization's rulesets and each repository's own rulesets, with their "
    "conditions, rules and bypass actors.",
    domain=Domain.CODE,
    role=Role.READ,
    input_model=OrgNameArgs,
    output_model=TargetRulesets,
    endpoint_class="github.rest.read",
    scope=org_scope,
)(list_rulesets_fn)
