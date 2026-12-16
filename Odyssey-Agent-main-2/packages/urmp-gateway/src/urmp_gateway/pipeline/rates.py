import asyncio
import math
import secrets
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from importlib.resources import files
from importlib.resources.abc import Traversable
from typing import Annotated, Literal, Protocol, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import ToolErrorCode
from urmp_contracts.errors import ConfigError, describe_validation_error

from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.creds import CredentialPurpose
from urmp_gateway.registry import ToolRegistry

PositiveInt = Annotated[int, Field(gt=0)]
Provider = Literal["ado", "github"]


def _check_owner(provider: Provider, classes: Mapping[str, object]) -> None:
    for name in classes:
        if not name.startswith(f"{provider}."):
            raise ValueError(f"endpoint class {name} does not belong to {provider}")


class AdoWindow(ContractModel):
    window_seconds: PositiveInt
    budget: PositiveInt


class AdoClass(ContractModel):
    weight: PositiveInt
    concurrency: PositiveInt


class AdoLimits(ContractModel):
    global_tstu: AdoWindow
    park_default_seconds: PositiveInt
    endpoint_classes: dict[str, AdoClass]

    @model_validator(mode="after")
    def _classes_fit(self) -> Self:
        _check_owner("ado", self.endpoint_classes)
        for name, cls in self.endpoint_classes.items():
            if cls.weight > self.global_tstu.budget:
                raise ValueError(f"{name}: weight is larger than the whole budget")
        return self


class GitHubSecondary(ContractModel):
    max_concurrency: PositiveInt
    content_create_per_minute: PositiveInt
    park_default_seconds: PositiveInt


class GitHubClass(ContractModel):
    resource: Literal["core", "graphql"]
    counts_as_content_create: bool = False
    # The class a GET under this one is billed to: GitHub counts content creation for requests
    # that create or change content, not for a write tool's own reads (ADR-068).
    reads_as: str | None = None


class GitHubLimits(ContractModel):
    secondary: GitHubSecondary
    endpoint_classes: dict[str, GitHubClass]

    @model_validator(mode="after")
    def _classes_belong(self) -> Self:
        _check_owner("github", self.endpoint_classes)
        for name, cls in self.endpoint_classes.items():
            target = self.endpoint_classes.get(cls.reads_as) if cls.reads_as else None
            if cls.reads_as is not None and (target is None or target.counts_as_content_create):
                raise ValueError(f"{name}: reads_as must name a class that creates nothing")
        return self


class RateLimits(ContractModel):
    budget_wait_seconds: Annotated[float, Field(ge=0)]
    ado: AdoLimits
    github: GitHubLimits

    def endpoint_classes(self) -> frozenset[str]:
        return frozenset(self.ado.endpoint_classes) | frozenset(self.github.endpoint_classes)


def load_rate_limits(source: Traversable) -> RateLimits:
    try:
        return RateLimits.model_validate(yaml.safe_load(source.read_text(encoding="utf-8")))
    except yaml.YAMLError:
        raise ConfigError(f"rate limits {source.name} is not valid yaml") from None
    except ValidationError as error:
        raise ConfigError(
            f"invalid rate limits {source.name}: {describe_validation_error(error)}"
        ) from None


RATE_LIMITS = load_rate_limits(files("urmp_gateway") / "config" / "limits.yaml")


# Startup check for the composition root: every tool's rate bucket must have limits.
def check_endpoint_classes(registry: ToolRegistry, limits: RateLimits) -> None:
    missing = sorted({spec.endpoint_class for spec in registry.all()} - limits.endpoint_classes())
    if missing:
        raise ConfigError(f"tools use endpoint classes without rate limits: {', '.join(missing)}")


# Budget state per credential, stored as JSON. Times are epoch seconds from the gateway clock.
class _Mutable(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Lease(_Mutable):
    endpoint_class: str
    expires: float


class Bucket(_Mutable):
    tokens: float
    at: float


class Primary(_Mutable):
    remaining: int
    reset: float


class BudgetState(_Mutable):
    parked_until: float = 0.0
    leases: dict[str, Lease] = Field(default_factory=dict)
    bucket: Bucket | None = None
    primary: dict[str, Primary] = Field(default_factory=dict)

    def park(self, until: float) -> None:
        self.parked_until = max(self.parked_until, until)

    def refill(self, capacity: float, per_second: float, now: float) -> Bucket:
        if self.bucket is None:
            self.bucket = Bucket(tokens=capacity, at=now)
        else:
            gained = max(0.0, now - self.bucket.at) * per_second
            self.bucket = Bucket(tokens=min(capacity, self.bucket.tokens + gained), at=now)
        return self.bucket


@dataclass(frozen=True, slots=True)
class Observation:
    status: int
    headers: Mapping[str, str]
    # Set when the body says a rate limit was hit: GitHub answers secondary limits with 403,
    # which otherwise means a permission problem.
    rate_limited: bool = False

    def header(self, name: str) -> str | None:
        return next((v for k, v in self.headers.items() if k.lower() == name), None)

    def number(self, name: str) -> float | None:
        try:
            value = float(self.header(name) or "")
        except ValueError:
            return None
        return value if math.isfinite(value) else None


Denial = tuple[float, str]


class ProviderPolicy(Protocol):
    def admit(
        self, state: BudgetState, credential: str, endpoint_class: str, now: float
    ) -> Denial | None: ...

    def observe(
        self, state: BudgetState, endpoint_class: str, obs: Observation, now: float
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class AdoPolicy:
    limits: AdoLimits

    def admit(
        self, state: BudgetState, credential: str, endpoint_class: str, now: float
    ) -> Denial | None:
        cls = self.limits.endpoint_classes[endpoint_class]
        in_use = sum(1 for lease in state.leases.values() if lease.endpoint_class == endpoint_class)
        if in_use >= cls.concurrency:
            return 1.0, f"{endpoint_class} concurrency limit reached"
        window = self.limits.global_tstu
        rate = window.budget / window.window_seconds
        bucket = state.refill(window.budget, rate, now)
        if bucket.tokens < cls.weight:
            return (cls.weight - bucket.tokens) / rate, f"{credential} rate budget is used up"
        bucket.tokens -= cls.weight
        return None

    # ADO sends these headers when it starts delaying or blocking an identity.
    def observe(
        self, state: BudgetState, endpoint_class: str, obs: Observation, now: float
    ) -> None:
        retry = obs.number("retry-after")
        if retry is not None and retry > 0:
            state.park(now + retry)
        elif obs.status == 429:
            state.park(now + self.limits.park_default_seconds)
        window = self.limits.global_tstu
        rate = window.budget / window.window_seconds
        remaining, limit = obs.number("x-ratelimit-remaining"), obs.number("x-ratelimit-limit")
        if remaining is not None and remaining >= 0 and limit is not None and limit > 0:
            bucket = state.refill(window.budget, rate, now)
            bucket.tokens = min(bucket.tokens, window.budget * remaining / limit)
        delay = obs.number("x-ratelimit-delay")
        if delay is not None and delay > 0:
            state.refill(window.budget, rate, now).tokens = 0.0


@dataclass(frozen=True, slots=True)
class GitHubPolicy:
    limits: GitHubLimits

    def admit(
        self, state: BudgetState, credential: str, endpoint_class: str, now: float
    ) -> Denial | None:
        cls = self.limits.endpoint_classes[endpoint_class]
        secondary = self.limits.secondary
        if len(state.leases) >= secondary.max_concurrency:
            return 1.0, f"{credential} concurrency limit reached"
        primary = state.primary.get(cls.resource)
        if primary is not None and primary.reset <= now:
            del state.primary[cls.resource]
            primary = None
        if primary is not None and primary.remaining <= 0:
            return primary.reset - now, f"{credential} {cls.resource} rate limit is used up"
        if cls.counts_as_content_create:
            per_minute = secondary.content_create_per_minute
            bucket = state.refill(per_minute, per_minute / 60, now)
            if bucket.tokens < 1:
                return (1 - bucket.tokens) * 60 / per_minute, f"{credential} content limit reached"
            bucket.tokens -= 1
        if primary is not None:
            primary.remaining -= 1
        return None

    # GitHub's guidance: honour retry-after; if remaining is 0, wait for the reset; otherwise
    # wait at least a minute.
    def observe(
        self, state: BudgetState, endpoint_class: str, obs: Observation, now: float
    ) -> None:
        remaining, reset = obs.number("x-ratelimit-remaining"), obs.number("x-ratelimit-reset")
        resource = (
            obs.header("x-ratelimit-resource")
            or self.limits.endpoint_classes[endpoint_class].resource
        )
        if remaining is not None and remaining >= 0 and reset is not None:
            state.primary[resource] = Primary(remaining=int(remaining), reset=reset)
        limited = obs.status == 429 or (obs.status == 403 and obs.rate_limited)
        retry = obs.number("retry-after")
        if retry is not None and retry > 0:
            state.park(now + retry)
        elif limited and remaining != 0:
            state.park(now + self.limits.secondary.park_default_seconds)


class BudgetStore(Protocol):
    async def update[R](self, key: str, change: Callable[[BudgetState], R]) -> R: ...


class InMemoryBudgetStore:
    def __init__(self) -> None:
        self._data: dict[str, str] = {}
        self._lock = asyncio.Lock()

    async def update[R](self, key: str, change: Callable[[BudgetState], R]) -> R:
        async with self._lock:
            raw = self._data.get(key)
            state = BudgetState.model_validate_json(raw) if raw else BudgetState()
            result = change(state)
            self._data[key] = state.model_dump_json()
            return result


@dataclass(frozen=True, slots=True)
class Grant:
    credential: CredentialPurpose
    endpoint_class: str
    lease_id: str


def _prune(state: BudgetState, now: float) -> None:
    state.leases = {k: v for k, v in state.leases.items() if v.expires > now}


# Pipeline step 7 (doc 10, 2.5; ADR-014), taken per provider request so pagination is counted.
# A request short of the gateway's own budget or of a concurrency slot waits for it, up to
# budget_wait_seconds (ADR-041): refused instead, a tool that makes many requests would start
# again each time and never finish. A provider's park is not waited out; it goes back to the
# caller as RATE_LIMITED with its delay (ADR-023).
class RateLimiter:
    def __init__(
        self,
        limits: RateLimits,
        store: BudgetStore,
        clock: Callable[[], datetime],
        *,
        lease_seconds: float = 120,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._store = store
        self._clock = clock
        self._lease_seconds = lease_seconds
        self._wait_seconds = limits.budget_wait_seconds
        self._sleep = sleep
        self._policies: Mapping[Provider, ProviderPolicy] = {
            "ado": AdoPolicy(limits.ado),
            "github": GitHubPolicy(limits.github),
        }
        self._classes: Mapping[str, Provider] = {
            **dict.fromkeys(limits.ado.endpoint_classes, "ado"),
            **dict.fromkeys(limits.github.endpoint_classes, "github"),
        }
        self._reads_as: Mapping[str, str] = {
            name: cls.reads_as
            for name, cls in limits.github.endpoint_classes.items()
            if cls.reads_as is not None
        }

    def _policy(self, credential: CredentialPurpose, endpoint_class: str) -> ProviderPolicy:
        provider = self._classes.get(endpoint_class)
        if provider is None:
            raise ConfigError(f"endpoint class {endpoint_class} has no rate limits")
        if not credential.value.startswith(f"{provider}."):
            raise ConfigError(f"endpoint class {endpoint_class} cannot use {credential}")
        return self._policies[provider]

    # reading: the request only reads, so a class that names reads_as is billed as that one.
    async def acquire(
        self, credential: CredentialPurpose, endpoint_class: str, *, reading: bool = False
    ) -> Grant:
        if reading:
            endpoint_class = self._reads_as.get(endpoint_class, endpoint_class)
        waited = 0.0
        while True:
            grant, denial, parked = await self._admit(credential, endpoint_class)
            if grant is not None:
                return grant
            seconds, reason = denial
            if parked or waited + seconds > self._wait_seconds:
                raise GatewayError(
                    ToolErrorCode.RATE_LIMITED,
                    reason,
                    retry_after_seconds=max(1, math.ceil(seconds)),
                )
            await self._sleep(seconds)
            waited += seconds

    async def _admit(
        self, credential: CredentialPurpose, endpoint_class: str
    ) -> tuple[Grant | None, Denial, bool]:
        policy = self._policy(credential, endpoint_class)
        lease_id = secrets.token_hex(8)
        now = self._clock().timestamp()
        parked = False

        def change(state: BudgetState) -> Denial | None:
            nonlocal parked
            _prune(state, now)
            if state.parked_until > now:
                parked = True
                return state.parked_until - now, f"{credential} is parked by the provider"
            denial = policy.admit(state, credential.value, endpoint_class, now)
            if denial is None:
                state.leases[lease_id] = Lease(
                    endpoint_class=endpoint_class, expires=now + self._lease_seconds
                )
            return denial

        denial = await self._store.update(credential.value, change)
        if denial is None:
            return Grant(credential, endpoint_class, lease_id), (0.0, ""), False
        return None, denial, parked

    # observation is None when the request got no response (timeout, connection error).
    async def release(self, grant: Grant, observation: Observation | None) -> None:
        policy = self._policy(grant.credential, grant.endpoint_class)
        now = self._clock().timestamp()

        def change(state: BudgetState) -> None:
            state.leases.pop(grant.lease_id, None)
            _prune(state, now)
            if observation is not None:
                policy.observe(state, grant.endpoint_class, observation, now)

        await self._store.update(grant.credential.value, change)
