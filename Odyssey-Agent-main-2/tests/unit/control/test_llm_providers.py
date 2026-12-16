from collections.abc import Mapping
from typing import Any

import httpx
import pytest
import yaml
from llm_fakes import MemoryLlmCallStore
from repo_layout import REPO_ROOT
from urmp_contracts.errors import SecretNotFoundError
from urmp_contracts.settings import BedrockProviderSettings, LlmSettings, load_settings
from urmp_control.llm.bedrock import BedrockChat
from urmp_control.llm.gateway import LlmGateway
from urmp_control.llm.gemini import GeminiChat
from urmp_control.llm.providers import llm_gateway_from_settings
from urmp_control.llm.types import CallContext, ChatRequest, Message
from urmp_secrets.env import EnvSecretBackend
from urmp_secrets.resolver import SecretBackend

pytestmark = pytest.mark.unit

EXAMPLE = REPO_ROOT / "config" / "profiles" / "example.yaml"
REQUEST = ChatRequest(messages=(Message.user("hi"),), max_output_tokens=8)
REPLY = {
    "candidates": [{"content": {"parts": [{"text": "hello"}]}, "finishReason": "STOP"}],
}
CALL = CallContext(
    tenant="contoso-poc",
    run_id="run_0001",
    agent="mapping_agent",
    invocation_id="inv-1",
    prompt_version="mapping_agent@1",
)
BEDROCK = {"kind": "bedrock", "region": "ap-south-1", "guardrail": {"id": "gr1", "version": "1"}}


def llm(change: Any = None) -> LlmSettings:
    raw = yaml.safe_load(EXAMPLE.read_text("utf-8"))
    if change is not None:
        change(raw["llm"])
    return LlmSettings.model_validate(raw["llm"])


class Api:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, json=REPLY)


def client(api: Api) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(api))


class Clients:
    def __init__(self) -> None:
        self.made: list[BedrockProviderSettings] = []

    def __call__(self, settings: BedrockProviderSettings) -> Any:
        self.made.append(settings)
        return object()


def build(
    settings: LlmSettings,
    http: httpx.AsyncClient,
    backends: Mapping[str, SecretBackend],
    clients: Clients | None = None,
) -> LlmGateway:
    return llm_gateway_from_settings(
        settings, http, backends, MemoryLlmCallStore(), bedrock_client=clients or Clients()
    )


def both_kinds(raw: dict[str, Any]) -> None:
    raw["providers"]["aws"] = BEDROCK
    raw["models"]["reasoning"]["provider"] = "aws"
    raw["models"]["reasoning"]["model"] = "apac.anthropic.claude-sonnet-5-5-v1:0"
    raw["models"]["reasoning"]["prompt_cache"] = True


def test_every_provider_kind_the_settings_accept_has_an_adapter() -> None:
    schema = LlmSettings.model_json_schema()["$defs"]
    kinds = {
        schema[name]["properties"]["kind"]["const"]
        for name in ("GeminiProviderSettings", "BedrockProviderSettings")
    }
    gateway = build(llm(both_kinds), client(Api()), {})
    adapters = {type(gateway.route(alias).provider) for alias in ("reasoning", "fast")}
    assert (kinds, adapters) == ({"gemini", "bedrock"}, {GeminiChat, BedrockChat})


def test_bedrock_adapter_gets_a_client_made_from_its_settings() -> None:
    clients, settings = Clients(), llm(both_kinds)
    route = build(settings, client(Api()), {}, clients).route("reasoning")
    aws = settings.providers["aws"]
    assert clients.made == [aws]
    assert isinstance(route.provider, BedrockChat)
    assert isinstance(aws, BedrockProviderSettings)
    assert route.provider.guardrail == aws.guardrail


def test_routes_carry_the_provider_name_price_and_cache_flag() -> None:
    settings = llm(both_kinds)
    route = build(settings, client(Api()), {}).route("reasoning")
    assert (route.provider_name, route.model, route.price, route.prompt_cache) == (
        "aws",
        "apac.anthropic.claude-sonnet-5-5-v1:0",
        settings.models.reasoning.price,
        True,
    )


def test_example_profile_builds_without_the_key_set() -> None:
    settings = load_settings(EXAMPLE, {}).llm
    build(settings, client(Api()), {"env": EnvSecretBackend({})})


async def test_aliases_call_the_configured_models_with_the_referenced_key() -> None:
    api = Api()
    backends = {"env": EnvSecretBackend({"GEMINI_API_KEY": "k-1"})}
    gateway = build(llm(), client(api), backends)
    assert (await gateway.invoke("fast", REQUEST, CALL)).text == "hello"
    await gateway.invoke("reasoning", REQUEST, CALL)
    paths = [r.url.path.rsplit("/", 1)[-1] for r in api.requests]
    assert paths == ["gemini-3.6-flash:generateContent", "gemini-4-hydrogen:generateContent"]
    assert {r.headers["x-goog-api-key"] for r in api.requests} == {"k-1"}


async def test_each_provider_uses_its_own_key() -> None:
    def two_accounts(raw: dict[str, Any]) -> None:
        raw["providers"]["team"] = {"kind": "gemini", "api_key_ref": "secret://env/TEAM_KEY"}
        raw["models"]["fast"]["provider"] = "team"

    api = Api()
    backends = {"env": EnvSecretBackend({"GEMINI_API_KEY": "k-1", "TEAM_KEY": "k-2"})}
    gateway = build(llm(two_accounts), client(api), backends)
    await gateway.invoke("fast", REQUEST, CALL)
    await gateway.invoke("reasoning", REQUEST, CALL)
    assert [r.headers["x-goog-api-key"] for r in api.requests] == ["k-2", "k-1"]


async def test_key_is_read_at_each_call_so_rotation_needs_no_restart() -> None:
    api, environ = Api(), {"GEMINI_API_KEY": "old"}
    gateway = build(llm(), client(api), {"env": EnvSecretBackend(environ)})
    await gateway.invoke("fast", REQUEST, CALL)
    environ["GEMINI_API_KEY"] = "new"
    await gateway.invoke("fast", REQUEST, CALL)
    assert [r.headers["x-goog-api-key"] for r in api.requests] == ["old", "new"]


async def test_missing_key_fails_the_call_and_sends_nothing() -> None:
    api = Api()
    gateway = build(llm(), client(api), {"env": EnvSecretBackend({})})
    with pytest.raises(SecretNotFoundError, match="GEMINI_API_KEY"):
        await gateway.invoke("fast", REQUEST, CALL)
    assert api.requests == []


def test_providers_share_one_http_client() -> None:
    def two_accounts(raw: dict[str, Any]) -> None:
        raw["providers"]["team"] = {"kind": "gemini", "api_key_ref": "secret://env/TEAM_KEY"}
        raw["models"]["fast"]["provider"] = "team"

    http = client(Api())
    gateway = build(llm(two_accounts), http, {})
    providers = [gateway.route(alias).provider for alias in ("reasoning", "fast")]
    assert all(isinstance(p, GeminiChat) and p.http is http for p in providers)
    assert providers[0] is not providers[1]


async def test_embed_calls_the_configured_embed_model_with_its_provider_key() -> None:
    requests: list[httpx.Request] = []

    def api(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"embeddings": [{"values": [0.5, 0.5]}]})

    backends = {"env": EnvSecretBackend({"GEMINI_API_KEY": "k-1"})}
    gateway = build(llm(), httpx.AsyncClient(transport=httpx.MockTransport(api)), backends)
    assert await gateway.embed(["text"], CALL, 2) == ((0.5, 0.5),)
    (request,) = requests
    assert request.url.path.endswith("/gemini-embedding-001:batchEmbedContents")
    assert request.headers["x-goog-api-key"] == "k-1"
