import asyncio
import base64
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import Literal, Protocol

import httpx
import jwt
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr, ValidationError
from urmp_contracts.errors import (
    ConfigError,
    CredentialNotPermittedError,
    CredentialRejectedError,
    CredentialUnavailableError,
)
from urmp_contracts.secret_ref import SecretRef
from urmp_contracts.settings import SourceSettings, TargetSettings
from urmp_secrets.resolver import SecretBackend, resolve_secret_ref


class CredentialPurpose(StrEnum):
    ADO_API = "ado.api"
    GITHUB_API = "github.api"
    GITHUB_GEI = "github.gei"
    # The rule sandbox's installation (ADR-065): only sandbox principals' calls use it.
    GITHUB_SANDBOX = "github.sandbox"


# Which tools may hold which credential (doc 10, 2.4). The GEI PAT belongs to a user with the
# migrator role, so only the bulk GEI tools get it. The two webhook tools read one ADO
# subscription's receiver URL with the ADO token, named in full (ADR-076).
PURPOSE_TOOL_PREFIXES: Mapping[CredentialPurpose, tuple[str, ...]] = MappingProxyType(
    {
        CredentialPurpose.ADO_API: (
            "ado.",
            "bulk.",
            "github.hooks.create",
            "github.hooks.get",
            "github.hooks.find",
            "github.hooks.delete",
        ),
        CredentialPurpose.GITHUB_API: ("github.", "bulk."),
        CredentialPurpose.GITHUB_GEI: ("bulk.gei.",),
        CredentialPurpose.GITHUB_SANDBOX: ("github.sandbox.", "github.rulesets."),
    }
)

Scheme = Literal["basic", "bearer"]


@dataclass(frozen=True, slots=True)
class Credential:
    purpose: CredentialPurpose
    scheme: Scheme
    secret: SecretStr
    refresh_at: datetime
    expires_at: datetime | None = None

    def authorization(self) -> SecretStr:
        value = self.secret.get_secret_value()
        if self.scheme == "basic":
            # ADO takes a PAT as basic auth with an empty user name.
            encoded = base64.b64encode(f":{value}".encode()).decode("ascii")
            return SecretStr(f"Basic {encoded}")
        return SecretStr(f"Bearer {value}")


class CredentialSource(Protocol):
    async def fetch(self, now: datetime) -> Credential: ...


# Re-read so a rotated PAT is picked up without restarting the gateway.
PAT_REREAD = timedelta(minutes=15)


@dataclass(frozen=True, slots=True)
class PatSource:
    purpose: CredentialPurpose
    ref: SecretRef
    scheme: Scheme
    backends: Mapping[str, SecretBackend] = field(repr=False)

    async def fetch(self, now: datetime) -> Credential:
        # Secret backends block (boto3), so they run off the event loop.
        secret = await asyncio.to_thread(resolve_secret_ref, self.ref, self.backends)
        return Credential(self.purpose, self.scheme, secret, now + PAT_REREAD)


GITHUB_API_URL = "https://api.github.com"
GITHUB_HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
# App JWTs may live at most 10 minutes; iat is backdated for clock drift (GitHub docs).
APP_JWT_BACKDATE = timedelta(seconds=60)
APP_JWT_LIFETIME = timedelta(minutes=9)
# Installation tokens live 1 hour and are refreshed at 50 minutes (doc 10, 2.4).
INSTALLATION_REFRESH_MARGIN = timedelta(minutes=10)


# Only the fields the broker needs: GitHub adds fields to these responses over time, and a new
# field must not stop the gateway from getting a token.
class _Installation(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)
    id: int = Field(gt=0)


class _AccessToken(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)
    token: str = Field(min_length=1)
    expires_at: AwareDatetime


def _is_rate_limited(response: httpx.Response) -> bool:
    # GitHub answers some rate limits with 403 rather than 429.
    remaining = response.headers.get("x-ratelimit-remaining")
    return response.status_code == 429 or (response.status_code == 403 and remaining == "0")


class GitHubAppSource:
    def __init__(
        self,
        *,
        org: str,
        app_id_ref: SecretRef,
        private_key_ref: SecretRef,
        backends: Mapping[str, SecretBackend],
        http: httpx.AsyncClient,
    ) -> None:
        self._org = org
        self._app_id_ref = app_id_ref
        self._private_key_ref = private_key_ref
        self._backends = backends
        self._http = http
        self._installation_id: int | None = None

    async def fetch(self, now: datetime) -> Credential:
        headers = {**GITHUB_HEADERS, "Authorization": f"Bearer {await self._app_jwt(now)}"}
        if self._installation_id is None:
            body = await self._call("GET", f"/orgs/{self._org}/installation", headers)
            self._installation_id = _parse(_Installation, body).id
        path = f"/app/installations/{self._installation_id}/access_tokens"
        try:
            body = await self._call("POST", path, headers)
        except CredentialRejectedError:
            # The app may have been reinstalled under a new id; look it up again next time.
            self._installation_id = None
            raise
        token = _parse(_AccessToken, body)
        if token.expires_at <= now:
            raise CredentialUnavailableError("github installation token is already expired")
        return Credential(
            CredentialPurpose.GITHUB_API,
            "bearer",
            SecretStr(token.token),
            refresh_at=token.expires_at - INSTALLATION_REFRESH_MARGIN,
            expires_at=token.expires_at,
        )

    async def _app_jwt(self, now: datetime) -> str:
        app_id = await asyncio.to_thread(resolve_secret_ref, self._app_id_ref, self._backends)
        key = await asyncio.to_thread(resolve_secret_ref, self._private_key_ref, self._backends)
        claims = {
            "iat": int((now - APP_JWT_BACKDATE).timestamp()),
            "exp": int((now + APP_JWT_LIFETIME).timestamp()),
            "iss": app_id.get_secret_value(),
        }
        try:
            return jwt.encode(claims, key.get_secret_value(), algorithm="RS256")
        except (ValueError, TypeError, jwt.PyJWTError):
            # from None: the key parser's message can quote the key material.
            raise CredentialRejectedError(
                "github app private key is not a usable RSA key"
            ) from None

    async def _call(self, method: str, path: str, headers: Mapping[str, str]) -> object:
        what = f"github {method} {path}"
        try:
            response = await self._http.request(method, GITHUB_API_URL + path, headers=headers)
        except httpx.HTTPError as error:
            # from None: the request attached to the error carries the app JWT.
            raise CredentialUnavailableError(
                f"{what}: github unreachable ({type(error).__name__})"
            ) from None
        status = response.status_code
        if _is_rate_limited(response) or status >= 500:
            raise CredentialUnavailableError(f"{what}: github answered {status}")
        if not response.is_success:
            raise CredentialRejectedError(f"{what}: github answered {status}")
        try:
            body: object = response.json()
        except ValueError:
            raise CredentialUnavailableError(f"{what}: response is not json") from None
        return body


def _parse[M: BaseModel](model: type[M], body: object) -> M:
    try:
        return model.model_validate(body)
    except ValidationError:
        # from None: the validation error quotes the body, which holds the token.
        raise CredentialUnavailableError(
            f"github returned an unexpected {model.__name__.strip('_').lower()} response"
        ) from None


# The one place the gateway turns secret refs into provider credentials (ADR-013; coding standards,
# secret resolution). Each purpose is fetched at most once at a time and cached until its
# refresh time.
class CredentialBroker:
    def __init__(
        self,
        sources: Mapping[CredentialPurpose, CredentialSource],
        clock: Callable[[], datetime],
    ) -> None:
        self._sources = dict(sources)
        self._clock = clock
        self._cached: dict[CredentialPurpose, Credential] = {}
        self._locks = {purpose: asyncio.Lock() for purpose in self._sources}

    async def get(self, purpose: CredentialPurpose, tool: str) -> Credential:
        if not tool.startswith(PURPOSE_TOOL_PREFIXES[purpose]):
            raise CredentialNotPermittedError(f"tool {tool} may not use the {purpose} credential")
        source = self._sources.get(purpose)
        if source is None:
            raise ConfigError(f"no credential source is configured for {purpose}")
        async with self._locks[purpose]:
            cached = self._cached.get(purpose)
            now = self._clock()
            if cached is not None and now < cached.refresh_at:
                return cached
            fresh = await source.fetch(now)
            self._cached[purpose] = fresh
            return fresh


def broker_from_settings(
    source: SourceSettings,
    target: TargetSettings,
    backends: Mapping[str, SecretBackend],
    http: httpx.AsyncClient,
    clock: Callable[[], datetime],
) -> CredentialBroker:
    sources: dict[CredentialPurpose, CredentialSource] = {
        CredentialPurpose.ADO_API: PatSource(
            CredentialPurpose.ADO_API, source.credential_ref, "basic", backends
        ),
        CredentialPurpose.GITHUB_API: GitHubAppSource(
            org=target.org,
            app_id_ref=target.app_id_ref,
            private_key_ref=target.app_credential_ref,
            backends=backends,
            http=http,
        ),
        CredentialPurpose.GITHUB_GEI: PatSource(
            CredentialPurpose.GITHUB_GEI, target.gei_pat_ref, "bearer", backends
        ),
    }
    # The same App, installed on the sandbox org: its own installation token.
    if target.sandbox_org is not None:
        sources[CredentialPurpose.GITHUB_SANDBOX] = GitHubAppSource(
            org=target.sandbox_org,
            app_id_ref=target.app_id_ref,
            private_key_ref=target.app_credential_ref,
            backends=backends,
            http=http,
        )
    return CredentialBroker(sources, clock)
