from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role
from urmp_contracts.tools.github import GitHubMeta, NoArgs

from urmp_gateway.pipeline.scope import Scope
from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.records import json_object, provider_record


def home_scope(args: NoArgs) -> Scope:
    return Scope(provider="github")


async def get_meta_fn(ctx: ToolContext, args: NoArgs) -> GitHubMeta:
    path = "/meta"
    body = json_object((await ctx.github.get(path)).json(), path)
    return provider_record(GitHubMeta, {"installed_version": body.get("installed_version")}, path)


get_meta = tool(
    name="github.meta.get",
    description=(
        "Gets what the GitHub API says about itself: the installed version on GitHub Enterprise"
        " Server, none on github.com."
    ),
    domain=Domain.GOVERNANCE,
    role=Role.READ,
    input_model=NoArgs,
    output_model=GitHubMeta,
    endpoint_class="github.rest.read",
    scope=home_scope,
)(get_meta_fn)
