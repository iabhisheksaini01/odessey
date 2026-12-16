import contextlib
import json
import math
import re
from collections.abc import AsyncIterator, Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal, Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import JsonValue, SecretStr
from urmp_contracts.envelopes import ToolErrorCode
from urmp_contracts.errors import (
    ConfigError,
    CredentialNotPermittedError,
    CredentialRejectedError,
    UrmpError,
)

from urmp_gateway.errors import (
    GatewayError,
    denied,
    provider_already_exists,
    provider_rate_limited,
    provider_rejected,
    provider_uncertain,
)
from urmp_gateway.pipeline.creds import Credential, CredentialBroker, CredentialPurpose
from urmp_gateway.pipeline.rates import Grant, Observation, RateLimiter

if TYPE_CHECKING:
    from urmp_gateway.registry import WriteEffects

Provider = Literal["ado", "github"]
Method = Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
Params = Mapping[str, str]

# Query strings go in params, never in the path, so a path cannot smuggle another host or query.
PLAIN_PATH = re.compile(r"^/(?!/)[^\s?#]*$")
MAX_PAGES = 1000
MAX_REDIRECTS = 3
CREATED = 201
DEFAULT_RATE_LIMIT_SECONDS = 60


@dataclass(frozen=True, slots=True)
class PageRequest:
    url: str
    params: Params | None


@dataclass(frozen=True, slots=True)
class ProviderResponse:
    status: int
    headers: Mapping[str, str]
    content: bytes
    next_page: PageRequest | None = None

    def json(self) -> JsonValue:
        try:
            value: JsonValue = json.loads(self.content)
        except ValueError:
            raise GatewayError(ToolErrorCode.UNREADABLE, "provider response is not json") from None
        return value


def _json_body(response: httpx.Response) -> object:
    try:
        return response.json()
    except ValueError:
        return None


# What differs between providers: where requests go, what a success looks like, and how the
# body says "rate limited", "already exists" or "there is another page".
class Dialect(Protocol):
    @property
    def provider(self) -> Provider: ...
    @property
    def credential(self) -> CredentialPurpose: ...
    @property
    def headers(self) -> Mapping[str, str]: ...
    def url(self, path: str, host: str | None, params: Params | None) -> str: ...
    def accepted(self, response: httpx.Response) -> bool: ...
    def rate_limited(self, response: httpx.Response) -> bool: ...
    def already_exists(self, response: httpx.Response) -> bool: ...
    def rejection(self, response: httpx.Response) -> str | None: ...
    def next_page(
        self, response: httpx.Response, url: str, params: Params | None
    ) -> PageRequest | None: ...


ADO_HOSTS = frozenset(
    {
        "dev.azure.com",
        "vssps.dev.azure.com",
        "vsaex.dev.azure.com",
        "feeds.dev.azure.com",
        "analytics.dev.azure.com",
        "auditservice.dev.azure.com",
        "extmgmt.dev.azure.com",
    }
)
# Analytics OData is versioned in its path and takes no api-version parameter.
ADO_UNVERSIONED_HOSTS = frozenset({"analytics.dev.azure.com"})


@dataclass(frozen=True, slots=True)
class AdoDialect:
    org: str
    provider: Provider = "ado"
    credential: CredentialPurpose = CredentialPurpose.ADO_API

    @property
    def headers(self) -> Mapping[str, str]:
        return {"Accept": "application/json"}

    def url(self, path: str, host: str | None, params: Params | None) -> str:
        host = host or "dev.azure.com"
        if host not in ADO_HOSTS:
            raise ConfigError(f"ado host {host} is not allowed")
        # Each tool pins its api-version (doc 10, 2.10).
        if host not in ADO_UNVERSIONED_HOSTS and "api-version" not in (params or {}):
            raise ConfigError("ado requests must pin api-version")
        return f"https://{host}/{self.org}{path}"

    # A PAT that ADO does not accept gets 203 and an HTML sign-in page, not 401.
    def accepted(self, response: httpx.Response) -> bool:
        html = response.headers.get("content-type", "").startswith("text/html")
        return response.is_success and response.status_code != 203 and not html

    def rate_limited(self, response: httpx.Response) -> bool:
        return response.status_code == 429

    def already_exists(self, response: httpx.Response) -> bool:
        body = _json_body(response)
        type_key = body.get("typeKey", "") if isinstance(body, dict) else ""
        return response.status_code in (400, 422) and "AlreadyExists" in str(type_key)

    def rejection(self, response: httpx.Response) -> str | None:
        body = _json_body(response)
        type_key = body.get("typeKey") if isinstance(body, dict) else None
        return type_key if _identifier(type_key) else None

    def next_page(
        self, response: httpx.Response, url: str, params: Params | None
    ) -> PageRequest | None:
        token = response.headers.get("x-ms-continuationtoken")
        if token:
            return PageRequest(url, {**(params or {}), "continuationToken": token})
        return self._odata_next(response)

    # Analytics pages with @odata.nextLink, a whole URL. It is followed only within the same
    # host and organization, so a response cannot send the PAT anywhere else.
    def _odata_next(self, response: httpx.Response) -> PageRequest | None:
        body = _json_body(response)
        link = body.get("@odata.nextLink") if isinstance(body, dict) else None
        if link is None:
            return None
        parsed = httpx.URL(str(link))
        own = parsed.host in ADO_UNVERSIONED_HOSTS and parsed.path.startswith(f"/{self.org}/")
        if parsed.scheme != "https" or not own:
            raise GatewayError(ToolErrorCode.UNREADABLE, "a next page link leaves the organization")
        return PageRequest(str(parsed), None)


GITHUB_API = "https://api.github.com"


# A provider's identifiers in an error: names, codes and field paths, never sentences.
IDENTIFIER = re.compile(r"^[A-Za-z][A-Za-z0-9_./-]{0,63}$")
SCHEMA_FIELD = re.compile(r"For '(properties/[A-Za-z0-9_/]{1,64})'")
MAX_REJECTIONS = 3


def _identifier(value: object) -> bool:
    return isinstance(value, str) and IDENTIFIER.match(value) is not None


@dataclass(frozen=True, slots=True)
class GitHubDialect:
    provider: Provider = "github"
    credential: CredentialPurpose = CredentialPurpose.GITHUB_API

    @property
    def headers(self) -> Mapping[str, str]:
        return {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}

    def url(self, path: str, host: str | None, params: Params | None) -> str:
        if host not in (None, "api.github.com"):
            raise ConfigError(f"github host {host} is not allowed")
        return GITHUB_API + path

    def accepted(self, response: httpx.Response) -> bool:
        return response.is_success

    # GitHub answers secondary limits, and sometimes the primary one, with 403.
    def rate_limited(self, response: httpx.Response) -> bool:
        if response.status_code == 429:
            return True
        if response.status_code != 403:
            return False
        exhausted = response.headers.get("x-ratelimit-remaining") == "0"
        return exhausted or b"rate limit" in response.content.lower()

    def already_exists(self, response: httpx.Response) -> bool:
        body = _json_body(response)
        if response.status_code != 422 or not isinstance(body, dict):
            return False
        errors = body.get("errors")
        entries = errors if isinstance(errors, list) else []
        codes = [e.get("code") for e in entries if isinstance(e, dict)]
        return "already_exists" in codes or "already exists" in str(body.get("message", ""))

    # What GitHub refused, from its structured fields: each error's resource, field and code, or
    # the field path its schema check names in a fixed sentence. Never its free text.
    def rejection(self, response: httpx.Response) -> str | None:
        body = _json_body(response)
        if not isinstance(body, dict):
            return None
        errors = body.get("errors")
        found = []
        for entry in (errors if isinstance(errors, list) else [])[:MAX_REJECTIONS]:
            if not isinstance(entry, dict):
                continue
            where = ".".join(str(entry[k]) for k in ("resource", "field")
                             if _identifier(entry.get(k)))  # fmt: skip
            code = entry.get("code")
            if where or _identifier(code):
                found.append(f"{where}: {code if _identifier(code) else 'invalid'}")
        if not found and isinstance(message := body.get("message"), str):
            found = [f"{path}: invalid" for path in SCHEMA_FIELD.findall(message)[:MAX_REJECTIONS]]
        return "; ".join(found) or None

    def next_page(
        self, response: httpx.Response, url: str, params: Params | None
    ) -> PageRequest | None:
        link = response.links.get("next", {}).get("url")
        if link is None:
            return None
        if not link.startswith(GITHUB_API + "/"):
            raise GatewayError(ToolErrorCode.UNREADABLE, "next page link points outside the api")
        return PageRequest(link, None)


# The toolbox base (doc 10, 2.10; ADR-017): every provider request takes a rate budget, gets a
# credential from the broker, and is classified into the failure kinds the write path needs.
# It never retries or sleeps; retryable codes go back to the caller (doc 10, 2.5).
class ProviderHttp:
    def __init__(
        self,
        dialect: Dialect,
        http: httpx.AsyncClient,
        broker: CredentialBroker,
        limiter: RateLimiter,
        clock: Callable[[], datetime],
    ) -> None:
        self._dialect = dialect
        self._http = http
        self._broker = broker
        self._limiter = limiter
        self._clock = clock

    @property
    def provider(self) -> Provider:
        return self._dialect.provider

    # The organization a client is bound to: ADO's; None for GitHub, whose tools name theirs.
    @property
    def org(self) -> str | None:
        org = getattr(self._dialect, "org", None)
        return org if isinstance(org, str) else None

    def session(
        self, tool: str, endpoint_class: str, effects: "WriteEffects | None" = None
    ) -> "ProviderSession":
        return ProviderSession(self, tool, endpoint_class, effects)

    def url(self, path: str, host: str | None, params: Params | None) -> str:
        if not PLAIN_PATH.match(path):
            raise ValueError("path must be absolute, without query, fragment or whitespace")
        return self._dialect.url(path, host, params)

    # read_statuses: answers the calling tool reads itself instead of failing on, such as a
    # sandbox push that a ruleset refuses (ADR-065). A rate limit is never one of them.
    async def send(
        self,
        tool: str,
        endpoint_class: str,
        method: Method,
        url: str,
        params: Params | None,
        body: JsonValue | None,
        read_statuses: Collection[int] = (),
    ) -> ProviderResponse:
        what = f"{self.provider} {method} {urlsplit(url).path}"
        grant = await self._limiter.acquire(
            self._dialect.credential, endpoint_class, reading=method == "GET"
        )
        observation: Observation | None = None
        try:
            credential = await self._credential(tool)
            headers = {
                **self._dialect.headers,
                "Authorization": credential.authorization().get_secret_value(),
            }
            try:
                response = await self._http.request(
                    method, url, params=params, json=body, headers=headers
                )
            except httpx.TransportError as error:
                # from None: the request attached to the error carries the Authorization header.
                raise provider_uncertain(f"{what}: {type(error).__name__}") from None
            limited = self._dialect.rate_limited(response)
            observation = Observation(response.status_code, response.headers, limited)
            if response.status_code in read_statuses and not limited:
                return ProviderResponse(
                    response.status_code, dict(response.headers), response.content, None
                )
            return self._classify(what, response, limited, url, params)
        finally:
            await self._release(grant, observation)

    # The credential itself, for a provider that takes a token inside a request body, such as
    # GEI's source and target tokens (ADR-070). The broker still checks the tool may hold it.
    async def secret(self, tool: str) -> SecretStr:
        return (await self._credential(tool)).secret

    # A pre-signed link, such as a GEI migration log (ADR-070): sent without any credential, only
    # to https on an allowed host, within the read budget. Past max_bytes it fails rather than
    # cut the body short. No message names the link, whose query is its signature.
    # A signed link may redirect (GitHub's migration log answers 307 to its importer storage).
    # Each hop is checked against hosts and fetched without a token; the client itself never
    # follows redirects, so an API call cannot be sent somewhere else.
    async def download(
        self, endpoint_class: str, url: str, hosts: Collection[str], max_bytes: int
    ) -> bytes:
        grant = await self._limiter.acquire(self._dialect.credential, endpoint_class, reading=True)
        try:
            for _ in range(MAX_REDIRECTS + 1):
                what = f"{self.provider} download from {_allowed(url, hosts)}"
                body, url_next = await self._fetch(url, what, max_bytes)
                if url_next is None:
                    return body
                url = url_next
            raise GatewayError(ToolErrorCode.UNREADABLE,
                               f"{what} redirected more than {MAX_REDIRECTS} times")  # fmt: skip
        finally:
            await self._release(grant, None)

    async def _fetch(self, url: str, what: str, max_bytes: int) -> tuple[bytes, str | None]:
        body = bytearray()
        try:
            async with self._http.stream("GET", url) as response:
                if response.status_code >= 500:
                    raise provider_uncertain(f"{what} answered {response.status_code}")
                if response.is_redirect:
                    return b"", str(response.next_request.url) if response.next_request else None
                if response.status_code != 200:
                    raise provider_rejected(
                        response.status_code, f"{what} answered {response.status_code}"
                    )
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > max_bytes:
                        raise GatewayError(ToolErrorCode.UNREADABLE,
                                           f"{what} is larger than {max_bytes} bytes")  # fmt: skip
        except httpx.TransportError as error:
            raise provider_uncertain(f"{what}: {type(error).__name__}") from None
        return bytes(body), None

    async def _credential(self, tool: str) -> Credential:
        try:
            return await self._broker.get(self._dialect.credential, tool)
        except CredentialNotPermittedError as error:
            raise denied(str(error)) from None
        except CredentialRejectedError as error:
            raise GatewayError(ToolErrorCode.PROVIDER_REJECTED, str(error)) from None
        except UrmpError as error:
            if error.retryable:
                raise GatewayError(ToolErrorCode.PROVIDER_5XX, str(error)) from None
            raise

    async def _release(self, grant: Grant, observation: Observation | None) -> None:
        # The lease expires on its own. Losing one header correction must not turn a request
        # that already reached the provider into an error.
        with contextlib.suppress(GatewayError):
            await self._limiter.release(grant, observation)

    def _classify(
        self,
        what: str,
        response: httpx.Response,
        limited: bool,
        url: str,
        params: Params | None,
    ) -> ProviderResponse:
        status = response.status_code
        if self._dialect.accepted(response):
            return ProviderResponse(
                status,
                dict(response.headers),
                response.content,
                self._dialect.next_page(response, url, params),
            )
        if limited:
            raise provider_rate_limited(f"{what} was rate limited", self._wait(response), status)
        if status == 404:
            raise provider_rejected(404, f"{what} found nothing", ToolErrorCode.NOT_FOUND)
        if status == 409 or self._dialect.already_exists(response):
            raise provider_already_exists(status, f"{what} says the target already exists")
        if status >= 500:
            raise provider_uncertain(f"{what} answered {status}", status)
        detail = self._dialect.rejection(response)
        raise provider_rejected(
            status, f"{what} answered {status}" + (f" ({detail})" if detail else "")
        )

    def _wait(self, response: httpx.Response) -> int:
        obs = Observation(response.status_code, response.headers)
        retry = obs.number("retry-after")
        if retry is not None and retry > 0:
            return math.ceil(retry)
        reset = obs.number("x-ratelimit-reset")
        if reset is not None:
            return max(1, math.ceil(reset - self._clock().timestamp()))
        return DEFAULT_RATE_LIMIT_SECONDS


# A provider client bound to one tool and its endpoint class, as tools see it (ctx.ado,
# ctx.github).
@dataclass(frozen=True, slots=True)
class ProviderSession:
    client: ProviderHttp
    tool: str
    endpoint_class: str
    effects: "WriteEffects | None" = None

    async def request(
        self,
        method: Method,
        path: str,
        *,
        host: str | None = None,
        params: Params | None = None,
        json: JsonValue | None = None,
        read_statuses: Collection[int] = (),
    ) -> ProviderResponse:
        url = self.client.url(path, host, params)
        response = await self.client.send(
            self.tool, self.endpoint_class, method, url, params, json, read_statuses
        )
        # Only a POST answered 201 made a new object: GitHub also answers 201 to some PUTs on
        # objects that were already there, such as adding a collaborator (ADR-078).
        if self.effects is not None and method == "POST" and response.status == CREATED:
            self.effects.created = True
        return response

    async def get(
        self, path: str, *, host: str | None = None, params: Params | None = None
    ) -> ProviderResponse:
        return await self.request("GET", path, host=host, params=params)

    async def post(
        self,
        path: str,
        *,
        host: str | None = None,
        params: Params | None = None,
        json: JsonValue | None = None,
    ) -> ProviderResponse:
        return await self.request("POST", path, host=host, params=params, json=json)

    async def put(
        self,
        path: str,
        *,
        host: str | None = None,
        params: Params | None = None,
        json: JsonValue | None = None,
    ) -> ProviderResponse:
        return await self.request("PUT", path, host=host, params=params, json=json)

    async def patch(
        self,
        path: str,
        *,
        host: str | None = None,
        params: Params | None = None,
        json: JsonValue | None = None,
    ) -> ProviderResponse:
        return await self.request("PATCH", path, host=host, params=params, json=json)

    async def delete(
        self, path: str, *, host: str | None = None, params: Params | None = None
    ) -> ProviderResponse:
        return await self.request("DELETE", path, host=host, params=params)

    @property
    def org(self) -> str | None:
        return self.client.org

    async def secret(self) -> SecretStr:
        return await self.client.secret(self.tool)

    async def download(self, url: str, hosts: Collection[str], max_bytes: int) -> bytes:
        return await self.client.download(self.endpoint_class, url, hosts, max_bytes)

    # Exhaustive paging: past max_pages the call fails rather than return a partial list.
    async def pages(
        self,
        path: str,
        *,
        host: str | None = None,
        params: Params | None = None,
        max_pages: int = MAX_PAGES,
    ) -> AsyncIterator[ProviderResponse]:
        url: str = self.client.url(path, host, params)
        query = params
        for _ in range(max_pages):
            page = await self.client.send(self.tool, self.endpoint_class, "GET", url, query, None)
            yield page
            if page.next_page is None:
                return
            url, query = page.next_page.url, page.next_page.params
        raise GatewayError(ToolErrorCode.UNREADABLE, f"{path}: more than {max_pages} pages")


def _allowed(url: str, hosts: Collection[str]) -> str:
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme != "https" or not any(host == h or host.endswith(f".{h}") for h in hosts):
        raise GatewayError(ToolErrorCode.UNREADABLE, "the download link is not on an allowed host")
    return host
