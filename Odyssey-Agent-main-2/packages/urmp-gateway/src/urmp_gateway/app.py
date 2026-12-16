import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

import boto3
import httpx
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from redis.asyncio import Redis
from urmp_contracts.errors import ConfigError
from urmp_contracts.secret_ref import SecretRef
from urmp_contracts.settings import SecretStoreSettings, Settings, StorageSettings
from urmp_contracts.skill_pack import SkillPack, check_skills, load_skill_pack
from urmp_secrets.aws_sm import aws_secrets_client
from urmp_secrets.resolver import SecretBackend, resolve_secret_ref
from urmp_secrets.resolver import secret_backends as shared_secret_backends
from urmp_secrets.store import AwsSecretsManagerStore, FileSecretStore, SecretStore

from urmp_gateway.pipeline.authn import CallerTokenVerifier
from urmp_gateway.pipeline.authz import SkillGrants
from urmp_gateway.pipeline.creds import (
    CredentialBroker,
    CredentialPurpose,
    broker_from_settings,
)
from urmp_gateway.pipeline.handler import SANDBOX_CLIENT, Gateway, utc_now
from urmp_gateway.pipeline.rates import RATE_LIMITS, RateLimiter
from urmp_gateway.pipeline.scope import DenyRule, ScopePolicy
from urmp_gateway.pipeline.shape import ResponseShaper
from urmp_gateway.registry import GEI_CLIENT, ToolRegistry
from urmp_gateway.runner import JobRunner
from urmp_gateway.storage.artifacts import S3ArtifactStore
from urmp_gateway.storage.budgets import RedisBudgetStore
from urmp_gateway.storage.jobs import PostgresBulkJobStore
from urmp_gateway.storage.ledger import PostgresLedger
from urmp_gateway.storage.manifests import PostgresApprovedManifests
from urmp_gateway.storage.migrations import apply_migrations
from urmp_gateway.storage.operations import PostgresOperationStore
from urmp_gateway.toolboxes import GATEWAY_TOOLS
from urmp_gateway.toolboxes.github.attested import AttestedMap
from urmp_gateway.toolboxes.http import AdoDialect, GitHubDialect, ProviderHttp
from urmp_gateway.toolboxes.policy import served_policy

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_secretsmanager import SecretsManagerClient

# The gateway's composition root (doc 10, 2.11; ADR-021): every store, client and policy is
# built here from the profile, and nowhere else.

logger = logging.getLogger(__name__)

PROVIDER_TIMEOUT = httpx.Timeout(30.0, connect=10.0)
POOL_OPEN_TIMEOUT_SECONDS = 10.0


def _refs(settings: Settings) -> tuple[SecretRef, ...]:
    return (
        settings.source.credential_ref,
        settings.target.app_credential_ref,
        settings.target.app_id_ref,
        settings.target.gei_pat_ref,
        settings.storage.postgres_dsn_ref,
        settings.storage.redis_url_ref,
        settings.gateway.caller_token_public_key_ref,
    )


def _aws_secrets() -> "SecretsManagerClient":
    return boto3.client("secretsmanager")


def secret_backends(
    settings: Settings,
    environ: Mapping[str, str],
    aws_secrets: Callable[[], "SecretsManagerClient"] = _aws_secrets,
) -> dict[str, SecretBackend]:
    return shared_secret_backends(_refs(settings), environ, aws_secrets)


# The sandbox org's client (ADR-065), under its own credential; none without a sandbox org.
def _sandbox_client(
    settings: Settings, http: httpx.AsyncClient, broker: CredentialBroker, limiter: RateLimiter
) -> dict[str, ProviderHttp]:
    if settings.target.sandbox_org is None:
        return {}
    dialect = GitHubDialect(credential=CredentialPurpose.GITHUB_SANDBOX)
    return {SANDBOX_CLIENT: ProviderHttp(dialect, http, broker, limiter, utc_now)}


def scope_policy(settings: Settings) -> ScopePolicy:
    scopes = settings.gateway.allowed_scopes
    return ScopePolicy(
        tenant=settings.tenant,
        home_orgs={"ado": settings.source.org, "github": settings.target.org},
        allowed_orgs={"ado": frozenset(scopes.ado_orgs), "github": frozenset(scopes.github_orgs)},
        denied=tuple(
            DenyRule(r.provider, r.org, r.project, r.repository) for r in settings.gateway.deny
        ),
        sandbox_orgs=frozenset(filter(None, [settings.target.sandbox_org])),
    )


def load_caller_token_key(pem: str) -> EllipticCurvePublicKey:
    try:
        key = load_pem_public_key(pem.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        raise ConfigError("caller token public key is not a PEM public key") from None
    if not isinstance(key, EllipticCurvePublicKey):
        raise ConfigError("caller token public key must be an EC (P-256) key")
    return key


# Agents hold the read grants of their skill (doc 10, 3.4). A pack that names a tool this gateway
# does not have, or lists a tool under the wrong role, stops startup (doc 10, 3.3).
def skill_tools_from_pack(pack: SkillPack, registry: ToolRegistry) -> dict[str, SkillGrants]:
    problems = check_skills(pack, registry.infos())
    if problems:
        raise ConfigError(f"skill pack {pack.ref} does not fit this gateway: {'; '.join(problems)}")
    return {
        ref: skill.tools.read_grants() if skill.tools is not None else {}
        for ref, skill in pack.skills.items()
    }


# Credentials come from the standard AWS chain (instance role in AWS, AWS_* variables locally).
def _s3_client(storage: StorageSettings) -> "S3Client":
    if storage.s3_endpoint_url is None:
        return boto3.client("s3")
    return boto3.client(
        "s3",
        endpoint_url=str(storage.s3_endpoint_url),
        config=Config(s3={"addressing_style": "path"}),
    )


async def _check_bucket(s3: "S3Client", bucket: str) -> None:
    try:
        await asyncio.to_thread(s3.head_bucket, Bucket=bucket)
    except (BotoCoreError, ClientError) as error:
        raise ConfigError(
            f"artifact bucket {bucket} is not reachable ({type(error).__name__})"
        ) from None


async def _open_pool(dsn: str) -> AsyncConnectionPool[AsyncConnection[TupleRow]]:
    pool: AsyncConnectionPool[AsyncConnection[TupleRow]] = AsyncConnectionPool(dsn, open=False)
    await pool.open(wait=True, timeout=POOL_OPEN_TIMEOUT_SECONDS)
    return pool


# What the gateway and its bulk job runner share: storage, provider clients, artifacts, policy.
@dataclass(frozen=True, slots=True)
class GatewayServices:
    registry: ToolRegistry
    pool: AsyncConnectionPool[AsyncConnection[TupleRow]]
    clients: Mapping[str, ProviderHttp]
    artifacts: S3ArtifactStore
    scopes: ScopePolicy
    ledger: PostgresLedger
    jobs: PostgresBulkJobStore


@asynccontextmanager
async def gateway_services(
    settings: Settings, backends: Mapping[str, SecretBackend]
) -> AsyncIterator[GatewayServices]:
    async def secret(ref: SecretRef) -> str:
        value = await asyncio.to_thread(resolve_secret_ref, ref, backends)
        return value.get_secret_value()

    storage = settings.storage
    s3 = _s3_client(storage)
    await _check_bucket(s3, storage.s3_bucket)
    async with AsyncExitStack() as stack:
        pool = await _open_pool(await secret(storage.postgres_dsn_ref))
        stack.push_async_callback(pool.close)
        async with pool.connection() as conn:
            await apply_migrations(conn)
        redis: Redis = Redis.from_url(await secret(storage.redis_url_ref))
        stack.push_async_callback(redis.aclose)
        await redis.ping()
        http = await stack.enter_async_context(
            httpx.AsyncClient(timeout=PROVIDER_TIMEOUT, follow_redirects=False)
        )
        broker = broker_from_settings(settings.source, settings.target, backends, http, utc_now)
        limiter = RateLimiter(RATE_LIMITS, RedisBudgetStore(redis), utc_now)
        yield GatewayServices(
            registry=ToolRegistry.from_specs(GATEWAY_TOOLS),
            pool=pool,
            clients={
                "ado": ProviderHttp(
                    AdoDialect(settings.source.org), http, broker, limiter, utc_now
                ),
                "github": ProviderHttp(GitHubDialect(), http, broker, limiter, utc_now),
                GEI_CLIENT: ProviderHttp(
                    GitHubDialect(credential=CredentialPurpose.GITHUB_GEI),
                    http,
                    broker,
                    limiter,
                    utc_now,
                ),
                **_sandbox_client(settings, http, broker, limiter),
            },
            artifacts=S3ArtifactStore(s3, storage.s3_bucket),
            scopes=scope_policy(settings),
            ledger=PostgresLedger(pool),
            jobs=PostgresBulkJobStore(pool),
        )


@asynccontextmanager
async def gateway_from_settings(
    settings: Settings, environ: Mapping[str, str]
) -> AsyncIterator[Gateway]:
    backends = secret_backends(settings, environ)
    pem = await asyncio.to_thread(
        resolve_secret_ref, settings.gateway.caller_token_public_key_ref, backends
    )
    verifier = CallerTokenVerifier(load_caller_token_key(pem.get_secret_value()))
    pack = load_skill_pack(settings.skills.path)
    async with gateway_services(settings, backends) as services:
        skill_tools = skill_tools_from_pack(pack, services.registry)
        logger.info(
            "skill pack loaded pack=%s hash=%s skills=%d", pack.ref, pack.digest, len(pack.skills)
        )
        yield Gateway(
            registry=services.registry,
            verifier=verifier,
            skill_tools=skill_tools,
            manifests=PostgresApprovedManifests(services.pool),
            scopes=services.scopes,
            ledger=services.ledger,
            operations=PostgresOperationStore(services.pool),
            shaper=ResponseShaper(services.artifacts),
            clock=utc_now,
            clients=services.clients,
            jobs=services.jobs,
            attested=AttestedMap.load(settings.gateway.attested_identities),
            policy=served_policy(services.registry.all()),
            secrets=secret_store(settings.gateway.secret_store),
        )


# The store for secrets the platform makes (ADR-076); none configured, none built.
def secret_store(found: SecretStoreSettings | None) -> SecretStore | None:
    if found is None:
        return None
    if found.backend == "file" and found.root is not None:
        return FileSecretStore(found.root.expanduser())
    return AwsSecretsManagerStore(aws_secrets_client())


# The bulk job runner's root (ADR-044): the same services, no caller tokens or skill pack, since
# jobs were authorized when they were started.
@asynccontextmanager
async def runner_from_settings(
    settings: Settings, environ: Mapping[str, str]
) -> AsyncIterator[JobRunner]:
    async with gateway_services(settings, secret_backends(settings, environ)) as services:
        yield JobRunner(
            registry=services.registry,
            jobs=services.jobs,
            shaper=ResponseShaper(services.artifacts),
            scopes=services.scopes,
            ledger=services.ledger,
            clock=utc_now,
            clients=services.clients,
        )
