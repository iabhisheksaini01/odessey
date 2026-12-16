import asyncio
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

import httpx
from pydantic import SecretStr
from urmp_contracts.secret_ref import SecretRef
from urmp_contracts.settings import (
    BedrockProviderSettings,
    GeminiProviderSettings,
    LlmSettings,
    ModelRoute,
    ProviderSettings,
)
from urmp_secrets.resolver import SecretBackend, resolve_secret_ref

from urmp_control.llm.bedrock import BedrockChat, bedrock_client
from urmp_control.llm.gateway import EmbedRoute, LlmGateway, ModelProvider, Route, Runtime
from urmp_control.llm.gemini import GeminiChat
from urmp_control.llm.records import LlmCallStore
from urmp_control.llm.types import ChatAlias

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient

Backends = Mapping[str, SecretBackend]
BedrockClients = Callable[[BedrockProviderSettings], "BedrockRuntimeClient"]


def _gemini(
    settings: GeminiProviderSettings, http: httpx.AsyncClient, backends: Backends
) -> ModelProvider:
    # Read at each call, so a rotated key needs no restart and a missing key fails the call,
    # not startup.
    async def api_key() -> SecretStr:
        return await asyncio.to_thread(resolve_secret_ref, settings.api_key_ref, backends)

    return GeminiChat(http, api_key)


# A new provider kind is a settings model, an adapter module and one case here (ADR-022).
def _adapter(
    settings: ProviderSettings,
    http: httpx.AsyncClient,
    backends: Backends,
    bedrock_clients: BedrockClients,
) -> ModelProvider:
    match settings:
        case GeminiProviderSettings():
            return _gemini(settings, http, backends)
        case BedrockProviderSettings():
            return BedrockChat(bedrock_clients(settings), settings.guardrail)


# The secrets the profile's providers read: one more case per provider kind, next to _adapter.
def provider_secret_refs(settings: LlmSettings) -> tuple[SecretRef, ...]:
    refs: list[SecretRef] = []
    for provider in settings.providers.values():
        match provider:
            case GeminiProviderSettings():
                refs.append(provider.api_key_ref)
            case BedrockProviderSettings():
                pass
    return tuple(refs)


def _route(providers: Mapping[str, ModelProvider], route: ModelRoute) -> Route:
    if route.price is None:
        raise ValueError("chat routes are priced; LlmSettings checks this")
    return Route(
        providers[route.provider],
        route.provider,
        route.model,
        route.price,
        route.prompt_cache,
        route.rpm,
    )


def llm_gateway_from_settings(
    settings: LlmSettings,
    http: httpx.AsyncClient,
    backends: Backends,
    store: LlmCallStore,
    *,
    bedrock_client: BedrockClients = bedrock_client,
    runtime: Runtime | None = None,
) -> LlmGateway:
    providers = {
        name: _adapter(provider, http, backends, bedrock_client)
        for name, provider in settings.providers.items()
    }
    chat: dict[ChatAlias, Route] = {
        "reasoning": _route(providers, settings.models.reasoning),
        "fast": _route(providers, settings.models.fast),
    }
    embed = settings.models.embed
    embed_route = EmbedRoute(providers[embed.provider], embed.provider, embed.model, embed.price,
                             embed.rpm)  # fmt: skip
    return LlmGateway(
        chat,
        store,
        budgets=settings.budgets,
        guards=settings.guards,
        retry=settings.retry,
        runtime=runtime,
        embed=embed_route,
    )
