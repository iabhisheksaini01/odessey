import re
from collections.abc import Mapping
from decimal import Decimal
from ipaddress import IPv4Address
from pathlib import Path
from typing import Annotated, ClassVar, Literal, Self, get_args
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    BeforeValidator,
    Field,
    HttpUrl,
    IPvAnyAddress,
    PlainSerializer,
    ValidationError,
    WithJsonSchema,
    field_validator,
    model_validator,
)

from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import CALLER_TOKEN_MAX_SECONDS
from urmp_contracts.errors import ConfigError, SecretRefError, describe_validation_error
from urmp_contracts.human import RoleGrants
from urmp_contracts.ids import AgentName, NonEmpty, S3Bucket, Slug
from urmp_contracts.providers import ConstraintId
from urmp_contracts.secret_ref import BACKEND, PATH_SEGMENT, PREFIX, SecretRef

PLACEHOLDER = re.compile(r"\$\{([A-Z][A-Z0-9_]*)\}")
ADO_HOST = "dev.azure.com"


def _secret_ref(value: object) -> object:
    if not isinstance(value, str):
        return value
    try:
        return SecretRef.parse(value)
    except SecretRefError as error:
        raise ValueError(str(error)) from None


SECRET_REF_PATTERN = (
    rf"^{PREFIX}{BACKEND.pattern}/{PATH_SEGMENT.pattern}(?:/{PATH_SEGMENT.pattern})*$"
)
SecretRefField = Annotated[
    SecretRef,
    BeforeValidator(_secret_ref),
    PlainSerializer(str),
    WithJsonSchema({"type": "string", "pattern": SECRET_REF_PATTERN}),
]
AwsRegion = Annotated[str, Field(pattern=r"^[a-z]{2}(?:-[a-z]+)+-[0-9]+$")]
HostName = Annotated[
    str,
    Field(
        max_length=253,
        pattern=r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$",
    ),
]
CHAT_ALIASES = ("reasoning", "fast")
GitHubOrg = Annotated[str, Field(pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")]
GitHubLogin = Annotated[str, Field(pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")]
RepositoryPermission = Literal["read", "write", "admin", "none"]
# GitHub's rules for org custom properties: names of letters, digits and _ - $ #, up to 75
# characters; up to 200 allowed values of printable ASCII other than ", up to 75 characters.
PropertyName = Annotated[str, Field(pattern=r"^[A-Za-z0-9_$#-]{1,75}$")]
PropertyValue = Annotated[str, Field(pattern=r"^[ !#-~]{1,75}$")]
PropertyType = Literal["string", "single_select", "multi_select", "true_false", "url"]
SELECT_TYPES = frozenset({"single_select", "multi_select"})
MAX_ALLOWED_VALUES = 200
OrgNames = Annotated[tuple[NonEmpty, ...], Field(min_length=1)]


def _path_segments(url: HttpUrl) -> list[str]:
    return [segment for segment in (url.path or "").split("/") if segment]


class SourceSettings(ContractModel):
    provider: Literal["azure-devops"]
    org_url: HttpUrl
    credential_ref: SecretRefField

    @field_validator("org_url")
    @classmethod
    def _is_dev_azure_org_root(cls, url: HttpUrl) -> HttpUrl:
        if url.scheme != "https" or url.host != ADO_HOST or url.query:
            raise ValueError(f"must be https://{ADO_HOST}/<org>")
        if len(_path_segments(url)) != 1:
            raise ValueError(f"must be https://{ADO_HOST}/<org>")
        return url

    @property
    def org(self) -> str:
        return _path_segments(self.org_url)[0]


# GitHub's API does not say whether an org belongs to an Enterprise Managed Users enterprise,
# so the profile states it (doc 10, 6.1; ADR-040).
# The org settings the target foundation sets (doc 10, 6.3; ADR-043). The defaults are doc 10's.
class TargetBaseline(ContractModel):
    default_repository_permission: RepositoryPermission = "none"
    members_can_create_repositories: bool = False


# An org custom property the foundation defines (doc 10, 6.3; ADR-043). A select property takes
# its allowed values from the run: values_from "projects" means the source projects in scope.
class TargetProperty(ContractModel):
    name: PropertyName
    value_type: PropertyType
    description: Annotated[str, Field(min_length=1, max_length=255)]
    values_from: Literal["projects"] | None = None

    @model_validator(mode="after")
    def _values_fit_the_type(self) -> Self:
        if (self.value_type in SELECT_TYPES) != (self.values_from is not None):
            raise ValueError("values_from is set exactly when value_type is a select")
        return self


class TargetSettings(ContractModel):
    provider: Literal["github"]
    org: GitHubOrg
    app_credential_ref: SecretRefField
    app_id_ref: SecretRefField
    gei_pat_ref: SecretRefField
    emu: bool = False
    baseline: TargetBaseline = TargetBaseline()
    # The org rules are validated in before Phase 11; left out, the foundation check asks for it.
    sandbox_org: GitHubOrg | None = None
    # The user whose classic PAT runs GEI and who needs the migrator role; left out, the
    # foundation check asks for it.
    gei_user: GitHubLogin | None = None
    custom_properties: tuple[TargetProperty, ...] = ()

    @model_validator(mode="after")
    def _properties_are_named_once(self) -> Self:
        names = [p.name.lower() for p in self.custom_properties]
        if len(names) != len(set(names)):
            raise ValueError("custom_properties names a property twice")
        return self


# One entry per model provider account. The kind picks the adapter in urmp_control.llm
# (ADR-022); a kind is accepted here only once its adapter exists.
class GeminiProviderSettings(ContractModel):
    kind: Literal["gemini"]
    api_key_ref: SecretRefField


class BedrockGuardrail(ContractModel):
    id: Annotated[str, Field(pattern=r"^[a-z0-9]+$|^arn:aws(-[a-z-]+)?:bedrock:.+:guardrail/.+$")]
    version: Annotated[str, Field(pattern=r"^(DRAFT|[1-9][0-9]{0,7})$")]


# AWS Bedrock through the Converse API (ADR-003, ADR-029). Credentials come from the AWS default
# chain (an IAM role when deployed, an SSO profile locally), so there is no secret ref. Every
# call carries the guardrail. endpoint_url is the VPC interface endpoint, when there is one.
class BedrockProviderSettings(ContractModel):
    kind: Literal["bedrock"]
    region: AwsRegion
    guardrail: BedrockGuardrail
    endpoint_url: HttpUrl | None = None
    read_timeout_seconds: Annotated[int, Field(gt=0)] = 120


ProviderSettings = Annotated[
    GeminiProviderSettings | BedrockProviderSettings, Field(discriminator="kind")
]


# USD per million tokens, copied from the provider's price list. Prices change, so they live in
# the profile, never in code.
class TokenPrice(ContractModel):
    input: Annotated[Decimal, Field(ge=0)]
    output: Annotated[Decimal, Field(ge=0)]
    cache_read: Annotated[Decimal, Field(ge=0)]
    cache_write: Annotated[Decimal, Field(ge=0)]


# prompt_cache marks the static system prompt for the provider's prompt cache, for models that
# support it (Bedrock cachePoint). Gemini caches implicitly and takes no flag.
class ModelRoute(ContractModel):
    provider: Slug
    model: NonEmpty
    price: TokenPrice | None = None
    prompt_cache: bool = False
    # Requests per minute the account may send this model, from the provider's quota page
    # (ADR-042). Left out, the model is not paced.
    rpm: Annotated[int, Field(gt=0)] | None = None


# Code names an alias, never a provider or model id; this is where an alias gets both.
class ModelAliases(ContractModel):
    reasoning: ModelRoute
    fast: ModelRoute
    embed: ModelRoute


# per_agent_call_tokens: all model calls of one agent invocation. per_agent_type_calls: model
# calls of one agent type in one run, unless per_agent_type_calls_by_agent names that agent.
class Budgets(ContractModel):
    per_run_usd: Annotated[Decimal, Field(gt=0)]
    per_agent_call_tokens: Annotated[int, Field(gt=0)]
    per_agent_type_calls: Annotated[int, Field(gt=0)]
    per_agent_type_calls_by_agent: dict[AgentName, Annotated[int, Field(gt=0)]] = Field(
        default_factory=dict
    )


# Checks the LLM gateway runs around every call (doc 10, 4.1). An output URL whose host is not
# listed here is refused.
class LlmGuards(ContractModel):
    max_input_chars: Annotated[int, Field(gt=0)]
    allowed_url_hosts: tuple[HostName, ...] = ()


# Retries of retryable provider failures inside one gateway call: exponential backoff with full
# jitter. The defaults are doc 10's (4.1).
class LlmRetry(ContractModel):
    max_retries: Annotated[int, Field(ge=0)] = 4
    base_seconds: Annotated[float, Field(gt=0)] = 1.0
    max_seconds: Annotated[float, Field(gt=0)] = 20.0
    # The longest wait a rate-limited provider may name that is still waited out (ADR-042).
    max_rate_wait_seconds: Annotated[float, Field(gt=0)] = 60.0

    @model_validator(mode="after")
    def _cap_is_not_below_base(self) -> Self:
        if self.max_seconds < self.base_seconds:
            raise ValueError("max_seconds must not be below base_seconds")
        return self


class LlmSettings(ContractModel):
    providers: Annotated[dict[Slug, ProviderSettings], Field(min_length=1)]
    models: ModelAliases
    budgets: Budgets
    guards: LlmGuards
    retry: LlmRetry = LlmRetry()

    @model_validator(mode="after")
    def _aliases_name_known_providers(self) -> Self:
        for alias, route in self.models:
            if route.provider not in self.providers:
                raise ValueError(f"model alias {alias!r} names unknown provider {route.provider!r}")
        return self

    # Budgets are in USD, so every chat model needs its price.
    @model_validator(mode="after")
    def _chat_aliases_are_priced(self) -> Self:
        for alias in CHAT_ALIASES:
            if getattr(self.models, alias).price is None:
                raise ValueError(f"model alias {alias!r} needs a price")
        return self

    @model_validator(mode="after")
    def _prompt_cache_only_on_bedrock_chat(self) -> Self:
        for alias, route in self.models:
            if not route.prompt_cache:
                continue
            kind = self.providers[route.provider].kind
            if alias not in CHAT_ALIASES or kind != "bedrock":
                raise ValueError(
                    f"model alias {alias!r}: prompt_cache needs a bedrock chat route, not {kind}"
                )
        return self


class StorageSettings(ContractModel):
    postgres_dsn_ref: SecretRefField
    redis_url_ref: SecretRefField
    s3_bucket: S3Bucket
    receipts_bucket: S3Bucket
    # Unset means AWS S3; set for an S3-compatible store such as the local one.
    s3_endpoint_url: HttpUrl | None = None

    @model_validator(mode="after")
    def _buckets_differ(self) -> Self:
        if self.receipts_bucket == self.s3_bucket:
            raise ValueError("receipts_bucket must differ from s3_bucket")
        return self


class AllowedScopes(ContractModel):
    ado_orgs: OrgNames
    github_orgs: OrgNames


class DenyRule(ContractModel):
    provider: Literal["ado", "github"]
    org: NonEmpty
    project: NonEmpty | None = None
    repository: NonEmpty | None = None


class SecretStoreSettings(ContractModel):
    backend: Literal["aws-sm", "file"]
    root: Path | None = None

    @model_validator(mode="after")
    def _file_needs_a_root(self) -> Self:
        if (self.backend == "file") != (self.root is not None):
            raise ValueError("root is set for the file backend, and only for it")
        return self


class GatewaySettings(ContractModel):
    # Where callers reach the MCP endpoint; the gateway listens on its port and path.
    url: HttpUrl
    bind_host: IPvAnyAddress = IPv4Address("127.0.0.1")
    caller_token_public_key_ref: SecretRefField
    allowed_scopes: AllowedScopes
    deny: tuple[DenyRule, ...] = ()
    # A CSV of ado_email,github_login the platform lead attests (doc 10, 8.3; ADR-053). It holds
    # people's addresses, so it lives outside every repository; none means the step is skipped.
    attested_identities: Path | None = None
    # Where the platform stores secrets it makes, such as a webhook's (ADR-076): aws-sm when
    # deployed, a local directory (one 0600 file per secret, outside every repository) in
    # development. None means no tool that makes a secret can run.
    secret_store: "SecretStoreSettings | None" = None

    @field_validator("url")
    @classmethod
    def _has_an_endpoint_path(cls, url: HttpUrl) -> HttpUrl:
        if not _path_segments(url) or url.query or url.fragment:
            raise ValueError("must name the MCP endpoint path, such as http://host:8700/mcp")
        return url

    @model_validator(mode="after")
    def _deny_rules_name_allowed_orgs(self) -> Self:
        allowed = {
            "ado": self.allowed_scopes.ado_orgs,
            "github": self.allowed_scopes.github_orgs,
        }
        for rule in self.deny:
            if rule.org.casefold() not in {o.casefold() for o in allowed[rule.provider]}:
                raise ValueError(
                    f"deny rule org {rule.org!r} is not an allowed {rule.provider} org"
                )
        return self

    @property
    def port(self) -> int:
        port = self.url.port
        if port is None:
            raise ValueError("gateway.url has no port")
        return port

    @property
    def path(self) -> str:
        return "/" + "/".join(_path_segments(self.url))


# Hard limits of one agent invocation (doc 10, 4.2); the defaults are the plan's. Its tokens are
# llm.budgets.per_agent_call_tokens.
class AgentLimits(ContractModel):
    max_steps: Annotated[int, Field(gt=0)] = 12
    max_tool_calls: Annotated[int, Field(ge=0)] = 20
    wall_clock_seconds: Annotated[int, Field(gt=0)] = 180
    # Output cap of one model call. The LLM gateway lowers it to what the invocation's token
    # budget has left; some models refuse more than 8192.
    max_output_tokens: Annotated[int, Field(gt=0)] = 8192


# The skill pack folder (doc 10, 3.3); a relative path is taken from the working directory.
class SkillsSettings(ContractModel):
    path: Path


TemporalName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$")]


# Where the control worker reaches Temporal (doc 10, 5.1; ADR-035). max_payload_bytes is the
# plan's payload rule (~100 KB), enforced on every workflow and activity input and output. The
# activity timeouts bound one attempt and all attempts of one activity together.
class TemporalSettings(ContractModel):
    address: Annotated[
        str, Field(pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?:[0-9]{1,5}$")
    ]
    namespace: TemporalName
    control_queue: TemporalName
    max_payload_bytes: Annotated[int, Field(gt=0)] = 100_000
    # One agent token is minted per attempt and lives as long as the attempt.
    activity_attempt_seconds: Annotated[int, Field(gt=0, le=CALLER_TOKEN_MAX_SECONDS)] = 600
    activity_total_seconds: Annotated[int, Field(gt=0)] = 3600

    @model_validator(mode="after")
    def _total_holds_one_attempt(self) -> Self:
        if self.activity_total_seconds < self.activity_attempt_seconds:
            raise ValueError("activity_total_seconds must not be below activity_attempt_seconds")
        return self


# The control worker's own settings. It signs agent tokens with this key; the gateway checks
# them with gateway.caller_token_public_key_ref.
class ControlSettings(ContractModel):
    caller_token_signing_key_ref: SecretRefField
    postgres_pool_max_size: Annotated[int, Field(gt=0)] = 10
    # Until the control surface holds roles (doc 10, 15.3), the profile lists them; nobody holds
    # a role by default (ADR-037).
    roles: RoleGrants = RoleGrants()
    # How long an open decision waits before each reminder (5.3).
    reminder_seconds: Annotated[int, Field(ge=60)] = 14400
    # Hard stops accepted for every run, so they are not asked again (6.1; ADR-040).
    accepted_constraints: tuple[ConstraintId, ...] = ()


Weekday = Literal["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
WEEKDAYS: tuple[Weekday, ...] = get_args(Weekday)


# A weekly window in a timezone, e.g. Saturday 02:00 for 3 hours, Asia/Kolkata.
class QuietWindow(ContractModel):
    weekday: Weekday
    start: Annotated[str, Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")]
    hours: Annotated[int, Field(ge=1, le=24)]
    timezone: NonEmpty

    @model_validator(mode="after")
    def _known_timezone(self) -> Self:
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"timezone {self.timezone!r} is not an IANA timezone") from None
        return self


# The org plan's waves and quiet windows (doc 10, 10.2; ADR-058). Fewer pipeline runs than
# min_runs over analytics_days show no reliable quiet time, so the default window applies.
class PlanSettings(ContractModel):
    max_repos_per_wave: Annotated[int, Field(gt=0)] = 20
    window_hours: Annotated[int, Field(ge=1, le=24)] = 3
    analytics_days: Annotated[int, Field(ge=1, le=90)] = 30
    min_runs: Annotated[int, Field(ge=1)] = 20
    default_window: QuietWindow = QuietWindow(
        weekday="saturday", start="02:00", hours=3, timezone="Asia/Kolkata"
    )
    # Distinct approvers a plan needs, none of them the run's starter (doc 10, 10.4; ADR-060).
    approvals_required: Annotated[int, Field(ge=1, le=5)] = 1
    # Required checks from ADO's build validation (doc 10, 12.3 L5; ADR-072): until the pipeline
    # rewire, Azure Pipelines does not report to GitHub, so an enforced check blocks every pull
    # request. defer leaves them out of the rulesets, noted, for the rewire to add.
    status_checks: Literal["defer", "enforce"] = "defer"
    # The run stops before the org DAG for a human to leave objects out (ADR-079).
    scope_selection: bool = False


# Execution of an approved plan (doc 10, 12.2; ADR-068): batches of at most 25 operations, each
# written one after another, and how many batches run at once within the provider budget.
class ExecutionSettings(ContractModel):
    batch_size: Annotated[int, Field(ge=1, le=25)] = 25
    max_batches: Annotated[int, Field(ge=1, le=16)] = 2
    # A bulk operation's limits (ADR-070): a GEI import of a large repository takes hours.
    bulk_total_seconds: Annotated[int, Field(gt=0)] = 6 * 3600
    bulk_heartbeat_seconds: Annotated[int, Field(gt=0)] = 120
    bulk_poll_seconds: Annotated[int, Field(gt=0)] = 15


# The rule library's search (doc 10, 11.2; ADR-064): a similar approved rule at or above
# candidate is proposed for a sandbox run; one at or above example is shown to the Mapping Agent.
class RuleSearchSettings(ContractModel):
    candidate: Annotated[float, Field(gt=0, le=1)] = 0.85
    example: Annotated[float, Field(gt=0, le=1)] = 0.70
    max_examples: Annotated[int, Field(ge=0, le=10)] = 3

    @model_validator(mode="after")
    def _example_is_below_candidate(self) -> Self:
        if self.example >= self.candidate:
            raise ValueError("rules.search.example must be below rules.search.candidate")
        return self


class RuleSettings(ContractModel):
    search: RuleSearchSettings = RuleSearchSettings()


class Settings(ContractModel):
    schema_version: ClassVar[str] = "6.13.0"
    tenant: Slug
    source: SourceSettings
    target: TargetSettings
    llm: LlmSettings
    storage: StorageSettings
    gateway: GatewaySettings
    skills: SkillsSettings
    agents: AgentLimits = AgentLimits()
    temporal: TemporalSettings
    control: ControlSettings
    plan: PlanSettings = PlanSettings()
    execution: ExecutionSettings = ExecutionSettings()
    rules: RuleSettings = RuleSettings()

    # The gateway enforces allowed_scopes on every call (ADR-001). This check only stops a profile
    # whose own source or target the gateway would refuse.
    @model_validator(mode="after")
    def _orgs_are_in_allowed_scopes(self) -> Self:
        scopes = self.gateway.allowed_scopes
        if self.source.org.casefold() not in {o.casefold() for o in scopes.ado_orgs}:
            raise ValueError(
                f"source org {self.source.org!r} is not in gateway.allowed_scopes.ado_orgs"
            )
        if self.target.org.casefold() not in {o.casefold() for o in scopes.github_orgs}:
            raise ValueError(
                f"target org {self.target.org!r} is not in gateway.allowed_scopes.github_orgs"
            )
        sandbox = self.target.sandbox_org
        if sandbox and sandbox.casefold() not in {o.casefold() for o in scopes.github_orgs}:
            raise ValueError(
                f"sandbox org {sandbox!r} is not in gateway.allowed_scopes.github_orgs"
            )
        return self

    # An agent run its own wall clock allows must fit in one activity attempt.
    @model_validator(mode="after")
    def _attempt_outlasts_the_agent(self) -> Self:
        if self.temporal.activity_attempt_seconds <= self.agents.wall_clock_seconds:
            raise ValueError(
                "temporal.activity_attempt_seconds must exceed agents.wall_clock_seconds"
            )
        return self


def load_settings(path: Path, environ: Mapping[str, str]) -> Settings:
    raw = _read_profile(path)
    missing: set[str] = set()
    filled = _interpolate(raw, environ, missing)
    if missing:
        names = ", ".join(sorted(missing))
        raise ConfigError(f"profile {path.name} needs environment variables: {names}")
    try:
        return Settings.model_validate(filled)
    except ValidationError as error:
        # from None: the ValidationError text includes input values, which may be secrets.
        raise ConfigError(
            f"invalid profile {path.name}: {describe_validation_error(error)}"
        ) from None


def _read_profile(path: Path) -> dict[str, object]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"profile not found: {path}") from None
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError as error:
        where = getattr(error, "problem_mark", None)
        line = f" at line {where.line + 1}" if where else ""
        raise ConfigError(f"profile {path.name} is not valid yaml{line}") from None
    if not isinstance(loaded, dict):
        raise ConfigError(f"profile {path.name} must be a mapping at the top level")
    return loaded


def _interpolate(node: object, environ: Mapping[str, str], missing: set[str]) -> object:
    if isinstance(node, str):

        def substitute(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in environ:
                missing.add(name)
                return match.group(0)
            return environ[name]

        return PLACEHOLDER.sub(substitute, node)
    if isinstance(node, dict):
        return {key: _interpolate(value, environ, missing) for key, value in node.items()}
    if isinstance(node, list):
        return [_interpolate(item, environ, missing) for item in node]
    return node
