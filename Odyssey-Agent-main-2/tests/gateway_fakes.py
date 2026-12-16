from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

from cryptography.hazmat.primitives.asymmetric import ec
from pydantic import JsonValue, SecretStr
from urmp_contracts.base import ContractModel
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import (
    CallerContext,
    FieldChange,
    RequestPreview,
    Role,
    WouldAction,
    WouldResult,
    request_body_hash,
    tool_allowlist_hash,
)
from urmp_contracts.ids import make_operation_id
from urmp_contracts.manifests import args_digest
from urmp_control.llm.types import JsonObject
from urmp_control.tokens import issue_caller_token
from urmp_gateway.jobs import BulkJobStore
from urmp_gateway.pipeline.authn import CallerTokenVerifier
from urmp_gateway.pipeline.authz import (
    ApprovedManifests,
    ApprovedOperation,
    InMemoryManifests,
    SkillGrants,
)
from urmp_gateway.pipeline.creds import Credential, CredentialPurpose, Scheme
from urmp_gateway.pipeline.handler import Gateway
from urmp_gateway.pipeline.idempotency import InMemoryOperationStore
from urmp_gateway.pipeline.ledger import InMemoryLedger, Ledger
from urmp_gateway.pipeline.scope import DenyRule, Scope, ScopePolicy
from urmp_gateway.pipeline.shape import ArtifactStore, InMemoryArtifactStore, ResponseShaper
from urmp_gateway.registry import ToolContext, ToolRegistry, ToolSpec, tool
from urmp_gateway.toolboxes.github.attested import AttestedMap
from urmp_gateway.toolboxes.http import ProviderHttp
from urmp_gateway.toolboxes.policy import served_policy
from urmp_secrets.store import SecretStore

NOW = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
ARTIFACT_BUCKET = "contoso-poc-artifacts"


class StaticSource:
    def __init__(self, purpose: CredentialPurpose, secret: str, error: Exception | None = None):
        self.purpose, self.secret, self.error = purpose, secret, error

    async def fetch(self, now: datetime) -> Credential:
        if self.error is not None:
            raise self.error
        scheme: Scheme = "basic" if self.purpose is CredentialPurpose.ADO_API else "bearer"
        return Credential(self.purpose, scheme, SecretStr(self.secret), now + timedelta(hours=1))


SIGNING_KEY = ec.generate_private_key(ec.SECP256R1())
OTHER_KEY = ec.generate_private_key(ec.SECP256R1())
HASH = "sha256:" + "b" * 64
SKILL = "ado/repo.core@0.1.0"
OPERATION = make_operation_id(
    run_id="run_0007", target_entity="gh:contoso-target/x", action="create"
)


class RepoIn(ContractModel):
    project: str
    repository: str


class RepoOut(ContractModel):
    schema_version: ClassVar[str] = "1.0.0"
    name: str


class FindIn(ContractModel):
    repo: str


class RenameIn(ContractModel):
    owner: str | None = None
    repo: str
    new_name: str


# The rename the fakes' manifest approves, and the manifest itself (ADR-043).
RENAME = RenameIn(repo="payments-api", new_name="payments")
APPROVED: Mapping[str, Mapping[str, ApprovedOperation]] = {
    HASH: {OPERATION: ApprovedOperation(args_digest(RENAME))}
}


async def get_repo_fn(ctx: ToolContext, args: RepoIn) -> RepoOut:
    return RepoOut(name=args.repository)


async def failing_tool_fn(ctx: ToolContext, args: RepoIn) -> RepoOut:
    raise RuntimeError("bug in tool")


async def rename_repo_fn(ctx: ToolContext, args: RenameIn) -> RepoOut:
    return RepoOut(name=args.new_name)


def ado_scope(args: RepoIn) -> Scope:
    return Scope(provider="ado", project=args.project, repository=args.repository)


def github_scope(args: RenameIn) -> Scope:
    return Scope(provider="github", org=args.owner, repository=args.repo)


get_repo = tool(
    name="ado.git.get_repository",
    description="Fake tool ado.git.get_repository.",
    domain=Domain.CODE,
    role=Role.READ,
    input_model=RepoIn,
    output_model=RepoOut,
    endpoint_class="ado.rest.read",
    scope=ado_scope,
)(get_repo_fn)

list_refs = tool(
    name="ado.git.list_refs",
    description="Fake tool ado.git.list_refs.",
    domain=Domain.CODE,
    role=Role.READ,
    input_model=RepoIn,
    output_model=RepoOut,
    endpoint_class="ado.rest.read",
    scope=ado_scope,
)(get_repo_fn)

find_repo = tool(
    name="github.repos.get",
    description="Fake tool github.repos.get.",
    domain=Domain.CODE,
    role=Role.READ,
    input_model=RenameIn,
    output_model=RepoOut,
    endpoint_class="github.rest.read",
    scope=github_scope,
)(rename_repo_fn)

broken = tool(
    name="ado.git.broken",
    description="Fake tool ado.git.broken.",
    domain=Domain.CODE,
    role=Role.READ,
    input_model=RepoIn,
    output_model=RepoOut,
    endpoint_class="ado.rest.read",
    scope=ado_scope,
)(failing_tool_fn)


async def find_by_name_fn(ctx: ToolContext, args: FindIn) -> RepoOut:
    return RepoOut(name=args.repo)


def find_scope(args: FindIn) -> Scope:
    return Scope(provider="github", repository=args.repo)


find_by_name = tool(
    name="github.repos.find_by_name",
    description="Fake tool github.repos.find_by_name.",
    domain=Domain.CODE,
    role=Role.READ,
    input_model=FindIn,
    output_model=RepoOut,
    endpoint_class="github.rest.read",
    scope=find_scope,
)(find_by_name_fn)


def rename_body(args: RenameIn) -> dict[str, JsonValue]:
    return {"name": args.new_name}


async def plan_rename(ctx: ToolContext, args: RenameIn) -> WouldResult:
    return WouldResult(
        tool="github.repos.update",
        would=WouldAction.UPDATE,
        request_preview=RequestPreview(
            method="PATCH",
            path=f"/repos/contoso-target/{args.repo}",
            body_hash=request_body_hash(rename_body(args)),
        ),
        current={"name": args.repo},
        diff=[FieldChange(path="name", current=args.repo, proposed=args.new_name)],
    )


def rename_key(args: RenameIn) -> tuple[str, ...]:
    return (args.repo,)


rename_repo = tool(
    name="github.repos.update",
    description="Fake tool github.repos.update.",
    domain=Domain.CODE,
    role=Role.EXECUTE,
    input_model=RenameIn,
    output_model=RepoOut,
    endpoint_class="github.rest.write",
    scope=github_scope,
    natural_key=rename_key,
    read_back="github.repos.find_by_name",
    dry_run=plan_rename,
    request_body=rename_body,
)(rename_repo_fn)

SPECS: tuple[ToolSpec, ...] = (
    get_repo,
    list_refs,
    find_repo,
    broken,
    find_by_name,
    rename_repo,
)
SKILL_TOOLS: Mapping[str, SkillGrants] = {
    SKILL: {"ado.git.get_repository": {}, "ado.git.broken": {}}
}

SCOPES = ScopePolicy(
    tenant="contoso-poc",
    home_orgs={"ado": "contoso-source", "github": "contoso-target"},
    allowed_orgs={
        "ado": frozenset({"contoso-source"}),
        "github": frozenset({"contoso-target", "contoso-sandbox"}),
    },
    sandbox_orgs=frozenset({"contoso-sandbox"}),
    denied=(DenyRule(provider="ado", org="contoso-source", project="test1"),),
)


def caller(**overrides: Any) -> CallerContext:
    base: dict[str, Any] = {
        "run_id": "run_0007",
        "tenant": "contoso-poc",
        "principal": "agent:repo_agent",
        "role": "read",
        "skill": SKILL,
        "tool_allowlist_hash": tool_allowlist_hash(SKILL_TOOLS[SKILL]),
    }
    return CallerContext.model_validate({**base, **overrides})


def worker(**overrides: Any) -> CallerContext:
    base: dict[str, Any] = {
        "principal": "worker:wkr-1",
        "role": "execute",
        "skill": None,
        "tool_allowlist_hash": None,
        "manifest_hash": HASH,
        "operation_id": OPERATION,
    }
    return caller(**{**base, **overrides})


def token(
    ctx: CallerContext,
    *,
    key: ec.EllipticCurvePrivateKey = SIGNING_KEY,
    issued: datetime | None = None,
    ttl_seconds: int = 900,
) -> str:
    return issue_caller_token(ctx, key, now=issued or datetime.now(UTC), ttl_seconds=ttl_seconds)


def gateway(
    *,
    approved: Mapping[str, Mapping[str, ApprovedOperation]] | None = None,
    manifests: ApprovedManifests | None = None,
    specs: tuple[ToolSpec, ...] = SPECS,
    ledger: Ledger | None = None,
    clients: Mapping[str, ProviderHttp] | None = None,
    skill_tools: Mapping[str, SkillGrants] = SKILL_TOOLS,
    untrusted_skills: frozenset[str] = frozenset(),
    scopes: ScopePolicy = SCOPES,
    jobs: BulkJobStore | None = None,
    artifacts: ArtifactStore | None = None,
    attested: AttestedMap | None = None,
    secrets: SecretStore | None = None,
) -> Gateway:
    return Gateway(
        registry=ToolRegistry.from_specs(specs),
        verifier=CallerTokenVerifier(SIGNING_KEY.public_key()),
        skill_tools=skill_tools,
        manifests=manifests or InMemoryManifests(approved or {}),
        scopes=scopes,
        ledger=ledger or InMemoryLedger(),
        operations=InMemoryOperationStore(),
        shaper=ResponseShaper(
            artifacts=artifacts or InMemoryArtifactStore(ARTIFACT_BUCKET),
            untrusted_skills=untrusted_skills,
        ),
        clock=lambda: NOW,
        clients=clients or {},
        jobs=jobs,
        attested=attested or AttestedMap(),
        secrets=secrets,
        policy=served_policy(specs),
    )


def expired_token(ctx: CallerContext) -> str:
    return token(ctx, issued=datetime.now(UTC) - timedelta(hours=2))


# Tool calls straight into a gateway's pipeline, as one caller, without the MCP transport.
class InProcessTools:
    def __init__(self, gw: Gateway, caller: CallerContext) -> None:
        self.gw = gw
        self.caller = caller

    async def call(self, name: str, arguments: JsonObject) -> JsonObject:
        result = await self.gw.handle_tool_call(token(self.caller), name, arguments)
        # As the MCP server sends it.
        dumped: JsonObject = result.model_dump(mode="json", by_alias=True, serialize_as_any=True)
        return dumped


class InProcessSessions:
    def __init__(self, gw: Gateway) -> None:
        self.gw = gw
        self.callers: list[CallerContext] = []

    @asynccontextmanager
    async def session(self, caller: CallerContext) -> AsyncIterator[InProcessTools]:
        self.callers.append(caller)
        yield InProcessTools(self.gw, caller)
