import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Self

from pydantic import JsonValue
from urmp_contracts.base import ContractModel
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import WRITE_ROLES, CallerContext, ItemList, Role, WouldResult
from urmp_contracts.errors import ConfigError
from urmp_contracts.skill_pack import ToolInfo

from urmp_gateway.pipeline.scope import Scope

if TYPE_CHECKING:
    from urmp_contracts.tools.gateway import GatewayPolicy
    from urmp_secrets.store import SecretStore

    from urmp_gateway.jobs import BulkJobStore, JobProgress
    from urmp_gateway.toolboxes.github.attested import AttestedMap
    from urmp_gateway.toolboxes.http import ProviderHttp, ProviderSession

# The GitHub client that holds the GEI user's token (ADR-070); only bulk.gei.* tools get it.
GEI_CLIENT = "github_gei"
TOOL_NAME = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+$")
WRITE_HOOKS = ("natural_key", "read_back", "dry_run")


# What a write did beyond its output, filled in by the provider session while the write runs
# (ADR-078): whether the provider created an object, so a rollback undoes only what this run made.
@dataclass(slots=True)
class WriteEffects:
    created: bool = False


# What a tool function gets. ctx.ado and ctx.github are provider sessions bound to this tool
# and its endpoint class; a tool can reach only the provider its endpoint class names. Bulk
# tools and their read-backs reach the job store (ADR-044).
@dataclass(frozen=True, slots=True)
class ToolContext:
    caller: CallerContext
    tool: str = ""
    endpoint_class: str = ""
    clients: Mapping[str, "ProviderHttp"] = field(default_factory=dict)
    jobs: "BulkJobStore | None" = None
    # The attested identities file (ADR-053); empty when none is configured.
    attested: "AttestedMap | None" = None
    # What this gateway enforces, for the plan manifest (ADR-060).
    policy: "GatewayPolicy | None" = None
    # Where the platform keeps secrets it makes, such as a webhook's (ADR-076).
    secrets: "SecretStore | None" = None
    effects: WriteEffects | None = None

    @property
    def ado(self) -> "ProviderSession":
        return self._session("ado")

    @property
    def github(self) -> "ProviderSession":
        return self._session("github")

    @property
    def gei(self) -> "ProviderSession":
        return self._session("github", GEI_CLIENT)

    @property
    def job_store(self) -> "BulkJobStore":
        if self.jobs is None:
            raise ConfigError(f"{self.tool}: no bulk job store is configured")
        return self.jobs

    @property
    def gateway_policy(self) -> "GatewayPolicy":
        if self.policy is None:
            raise ConfigError(f"{self.tool}: the gateway policy was not computed at start-up")
        return self.policy

    @property
    def secret_store(self) -> "SecretStore":
        if self.secrets is None:
            raise ConfigError(f"{self.tool}: no secret store is configured")
        return self.secrets

    @property
    def attested_map(self) -> "AttestedMap":
        if self.attested is None:
            raise ConfigError(f"{self.tool}: no attested identities are configured")
        return self.attested

    def for_tool(self, tool: str, endpoint_class: str) -> "ToolContext":
        return replace(self, tool=tool, endpoint_class=endpoint_class)

    def _session(self, provider: str, name: str | None = None) -> "ProviderSession":
        if not self.endpoint_class.startswith(f"{provider}."):
            raise ConfigError(f"{self.tool} ({self.endpoint_class}) cannot call {provider}")
        client = self.clients.get(name or provider)
        if client is None:
            raise ConfigError(f"no {name or provider} client is configured")
        return client.session(self.tool, self.endpoint_class, self.effects)


ToolFn = Callable[[ToolContext, ContractModel], Awaitable[ContractModel]]
PlanFn = Callable[[ToolContext, ContractModel], Awaitable[WouldResult]]
# An action job (ADR-070): the work, resumable from its checkpoint; it returns the result rows.
JobFn = Callable[[ToolContext, ContractModel, "JobProgress"], Awaitable[ItemList[Any]]]


# The registry stores tools type-erased; the @tool decorator checks the concrete types once, at
# the edge, so each tool function keeps its own precise signature.
@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    # What the tool returns, for models and MCP clients choosing a tool (doc 10, 3.4).
    description: str
    domain: Domain
    role: Role
    input_model: type[ContractModel]
    output_model: type[ContractModel]
    endpoint_class: str
    scope: Callable[[ContractModel], Scope]
    fn: ToolFn
    destructive: bool = False
    natural_key: Callable[[ContractModel], tuple[str, ...]] | None = None
    read_back: str | None = None
    dry_run: PlanFn | None = None
    # A bulk tool's job runs this read tool and stores every item it returns (ADR-044), or runs
    # its own job function (ADR-070).
    bulk_source: str | None = None
    bulk_job: JobFn | None = None
    # The rule sandbox's tools (ADR-065): only a sandbox principal may call them, and the scope
    # check keeps that principal in the sandbox org.
    sandbox_only: bool = False
    # The request a write sends, from its arguments alone, with each id it looks up at call time
    # named by ref://; its dry run hashes this, and the handler checks it (ADR-067).
    request_body: Callable[[ContractModel], dict[str, JsonValue]] | None = None

    # MCP hints mirror the role so generic clients behave safely too (doc 10, 2.11).
    @property
    def annotations(self) -> dict[str, bool]:
        return {
            "readOnlyHint": self.role is Role.READ,
            "destructiveHint": self.destructive,
            "idempotentHint": self.role is Role.READ or self.natural_key is not None,
        }


def _narrow[M: ContractModel](model: type[M], value: ContractModel) -> M:
    if not isinstance(value, model):
        raise TypeError(f"expected {model.__name__}, got {type(value).__name__}")
    return value


def tool[In: ContractModel, Out: ContractModel](
    *,
    name: str,
    description: str,
    domain: Domain,
    role: Role,
    input_model: type[In],
    output_model: type[Out],
    endpoint_class: str,
    scope: Callable[[In], Scope],
    destructive: bool = False,
    natural_key: Callable[[In], tuple[str, ...]] | None = None,
    read_back: str | None = None,
    dry_run: Callable[[ToolContext, In], Awaitable[WouldResult]] | None = None,
    bulk_source: str | None = None,
    sandbox_only: bool = False,
    request_body: Callable[[In], dict[str, JsonValue]] | None = None,
) -> Callable[[Callable[[ToolContext, In], Awaitable[Out]]], ToolSpec]:
    def erase(fn: Callable[[ToolContext, In], Awaitable[Out]]) -> ToolFn:
        async def run(ctx: ToolContext, args: ContractModel) -> ContractModel:
            return await fn(ctx, _narrow(input_model, args))

        return run

    def erase_plan(fn: Callable[[ToolContext, In], Awaitable[WouldResult]]) -> PlanFn:
        async def plan(ctx: ToolContext, args: ContractModel) -> WouldResult:
            return await fn(ctx, _narrow(input_model, args))

        return plan

    def erased_scope(args: ContractModel) -> Scope:
        return scope(_narrow(input_model, args))

    erased_body = None
    if request_body is not None:
        body_fn = request_body

        def erased_body(args: ContractModel) -> dict[str, JsonValue]:
            return body_fn(_narrow(input_model, args))

    erased_key = None
    if natural_key is not None:
        key_fn = natural_key

        def erased_key(args: ContractModel) -> tuple[str, ...]:
            return key_fn(_narrow(input_model, args))

    def register(fn: Callable[[ToolContext, In], Awaitable[Out]]) -> ToolSpec:
        return ToolSpec(
            name=name,
            description=description,
            domain=domain,
            role=role,
            input_model=input_model,
            output_model=output_model,
            endpoint_class=endpoint_class,
            scope=erased_scope,
            fn=erase(fn),
            destructive=destructive,
            natural_key=erased_key,
            read_back=read_back,
            dry_run=erase_plan(dry_run) if dry_run is not None else None,
            bulk_source=bulk_source,
            sandbox_only=sandbox_only,
            request_body=erased_body,
        )

    return register


def _closed(model: type) -> bool:
    return isinstance(model, type) and issubclass(model, ContractModel)


def _check_spec(spec: ToolSpec) -> None:
    if not TOOL_NAME.match(spec.name):
        raise ConfigError(f"tool name {spec.name!r} must be dotted lower-case words")
    if not spec.description.strip():
        raise ConfigError(f"{spec.name}: a tool needs a description")
    if not TOOL_NAME.match(spec.endpoint_class):
        raise ConfigError(f"{spec.name}: endpoint_class must be dotted lower-case words")
    for model in ("input_model", "output_model"):
        if not _closed(getattr(spec, model)):
            raise ConfigError(f"{spec.name}: {model} must be a ContractModel (closed schema)")
    # Response shaping may move the items to an artifact; other fields would be lost (ADR-018).
    if issubclass(spec.output_model, ItemList) and set(spec.output_model.model_fields) != {"items"}:
        raise ConfigError(f"{spec.name}: a list output carries only items")
    if spec.role is Role.ADMIN:
        raise ConfigError(f"{spec.name}: there are no admin tools; break-glass uses normal tools")
    if spec.role in WRITE_ROLES:
        for hook in WRITE_HOOKS:
            if getattr(spec, hook) is None:
                raise ConfigError(f"{spec.name}: {spec.role} tools need {hook} (doc 10, 2.2)")
    else:
        for hook in (*WRITE_HOOKS, "request_body"):
            if getattr(spec, hook) is not None:
                raise ConfigError(f"{spec.name}: read tools cannot declare {hook}")
        if spec.destructive:
            raise ConfigError(f"{spec.name}: read tools cannot be destructive")
    jobs = (spec.bulk_source is not None) + (spec.bulk_job is not None)
    if jobs != (1 if spec.role is Role.BULK else 0):
        raise ConfigError(
            f"{spec.name}: bulk tools, and only they, name a bulk_source or a bulk_job"
        )


# The job runs the source with the bulk call's own arguments and stores its items.
def _check_bulk_source(spec: ToolSpec, source: ToolSpec | None) -> None:
    if source is None or source.role is not Role.READ:
        raise ConfigError(f"{spec.name}: bulk_source must name a registered read tool")
    if source.input_model is not spec.input_model:
        raise ConfigError(f"{spec.name}: bulk_source must take the same input model")
    if not issubclass(source.output_model, ItemList):
        raise ConfigError(f"{spec.name}: bulk_source must return a list of items")


@dataclass(frozen=True, slots=True)
class ToolRegistry:
    tools: Mapping[str, ToolSpec]

    @classmethod
    def from_specs(cls, specs: Iterable[ToolSpec]) -> Self:
        tools: dict[str, ToolSpec] = {}
        for spec in specs:
            _check_spec(spec)
            if spec.name in tools:
                raise ConfigError(f"tool {spec.name} is registered twice")
            tools[spec.name] = spec
        for spec in tools.values():
            if spec.read_back is None:
                continue
            target = tools.get(spec.read_back)
            if target is None or target.role is not Role.READ:
                raise ConfigError(f"{spec.name}: read_back must name a registered read tool")
            # What read-back finds becomes the write's stored output (ADR-016).
            if target.output_model is not spec.output_model:
                raise ConfigError(f"{spec.name}: read_back must return the same output model")
        for spec in tools.values():
            if spec.bulk_source is not None:
                _check_bulk_source(spec, tools.get(spec.bulk_source))
        return cls(MappingProxyType(dict(sorted(tools.items()))))

    def get(self, name: str) -> ToolSpec | None:
        return self.tools.get(name)

    def all(self) -> tuple[ToolSpec, ...]:
        return tuple(self.tools.values())

    # What skill pack checks need to know about each tool (doc 10, 3.3).
    def infos(self) -> dict[str, ToolInfo]:
        return {
            spec.name: ToolInfo(
                spec.name,
                spec.role,
                frozenset(
                    field.alias or name for name, field in spec.input_model.model_fields.items()
                ),
            )
            for spec in self.tools.values()
        }
