from collections.abc import Iterable
from importlib.metadata import version as installed_version
from importlib.resources import files

from urmp_contracts.canonical.entity import Domain
from urmp_contracts.digest import canonical_json, sha256_digest
from urmp_contracts.envelopes import Role
from urmp_contracts.tools.gateway import GatewayPolicy, GatewayPolicyArgs

from urmp_gateway.pipeline.scope import Scope
from urmp_gateway.registry import ToolContext, ToolSpec, tool

# The gateway's own policy, pinned into the plan manifest (doc 10, 10.4; ADR-060): the version
# serving, the rate limits file and what each tool may do. Computed once at start-up.


def gateway_policy(specs: Iterable[ToolSpec], limits: bytes, version: str) -> GatewayPolicy:
    tools = sorted(
        [s.name, s.role.value, s.destructive, s.dry_run is not None, s.read_back or ""]
        for s in specs
    )
    limits_sha256 = sha256_digest(limits)
    tools_sha256 = sha256_digest(canonical_json(tools))
    policy = {"version": version, "limits_sha256": limits_sha256, "tools_sha256": tools_sha256}
    return GatewayPolicy(**policy, policy_sha256=sha256_digest(canonical_json(policy)))


# The policy this installation serves: its rate limits file and its package version.
def served_policy(specs: Iterable[ToolSpec]) -> GatewayPolicy:
    limits = (files("urmp_gateway") / "config" / "limits.yaml").read_bytes()
    return gateway_policy(specs, limits, installed_version("urmp-gateway"))


def policy_scope(args: GatewayPolicyArgs) -> Scope:
    return Scope(provider="github", org=args.org)


async def get_policy_fn(ctx: ToolContext, args: GatewayPolicyArgs) -> GatewayPolicy:
    return ctx.gateway_policy


# Scoped to the target org a plan is sealed for; it reads no API, so it spends one read token.
get_policy = tool(
    name="gateway.policy.get",
    description=(
        "Returns the gateway's version and the digests of its rate limits and tool registry,"
        " which a plan manifest pins."
    ),
    domain=Domain.GOVERNANCE,
    role=Role.READ,
    input_model=GatewayPolicyArgs,
    output_model=GatewayPolicy,
    endpoint_class="github.rest.read",
    scope=policy_scope,
)(get_policy_fn)

POLICY_TOOLS: tuple[ToolSpec, ...] = (get_policy,)
