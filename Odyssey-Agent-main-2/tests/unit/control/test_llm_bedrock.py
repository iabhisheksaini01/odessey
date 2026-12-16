import io
import json
from collections.abc import Iterator
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Literal

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import EndpointConnectionError, NoCredentialsError, ParamValidationError
from botocore.response import StreamingBody
from botocore.stub import Stubber
from urmp_contracts.errors import (
    ConfigError,
    CredentialRejectedError,
    LlmBlockedError,
    LlmOutputInvalidError,
    LlmRateLimitedError,
    LlmRejectedError,
    LlmUnavailableError,
)
from urmp_contracts.settings import BedrockGuardrail, BedrockProviderSettings
from urmp_control.llm.bedrock import BedrockChat, bedrock_client
from urmp_control.llm.types import (
    ChatRequest,
    JsonObject,
    Message,
    Text,
    ToolCall,
    ToolDef,
    ToolReply,
    Untrusted,
    Usage,
)

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient

pytestmark = pytest.mark.unit

# Stubber checks every request against botocore's Bedrock Runtime service model before it
# answers, and every canned response against the response shape, so these tests hold the
# adapter to the real API contract without calling AWS.

MODEL = "apac.anthropic.claude-sonnet-5-5-v1:0"
GUARDRAIL = BedrockGuardrail(id="gr1abc", version="1")
GUARDRAIL_CONFIG = {"guardrailIdentifier": "gr1abc", "guardrailVersion": "1", "trace": "enabled"}
REQUEST = ChatRequest(system="be brief", messages=(Message.user("hi"),), max_output_tokens=64)
TRACED_EMAIL = "person@example.invalid"


@pytest.fixture
def client() -> "BedrockRuntimeClient":
    session = boto3.session.Session(
        aws_access_key_id="test",
        aws_secret_access_key="test",  # noqa: S106  fake credentials for an offline client
        region_name="ap-south-1",
    )
    return session.client("bedrock-runtime", config=Config(retries={"total_max_attempts": 1}))


@pytest.fixture
def stub(client: "BedrockRuntimeClient") -> Iterator[Stubber]:
    with Stubber(client) as stubber:
        yield stubber
        stubber.assert_no_pending_responses()


def reply(
    *content: dict[str, Any],
    stop: str = "end_turn",
    usage: dict[str, int] | None = None,
    trace: dict[str, Any] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "output": {"message": {"role": "assistant", "content": list(content) or [{"text": "ok"}]}},
        "stopReason": stop,
        "usage": usage or {"inputTokens": 5, "outputTokens": 2, "totalTokens": 7},
        "metrics": {"latencyMs": 9},
    }
    if trace is not None:
        body["trace"] = trace
    return body


def expected(**changes: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "modelId": MODEL,
        "messages": [{"role": "user", "content": [{"text": "hi"}]}],
        "system": [{"text": "be brief"}],
        "inferenceConfig": {"maxTokens": 64},
        "guardrailConfig": GUARDRAIL_CONFIG,
    }
    params.update(changes)
    return {k: v for k, v in params.items() if v is not None}


def pii(action: str) -> dict[str, Any]:
    entity = {"match": TRACED_EMAIL, "type": "EMAIL", "action": action, "detected": True}
    return {"sensitiveInformationPolicy": {"piiEntities": [entity], "regexes": []}}


async def chat(client: "BedrockRuntimeClient", request: ChatRequest = REQUEST) -> Any:
    return await BedrockChat(client, GUARDRAIL).chat(MODEL, request)


class TestRequest:
    async def test_sends_system_messages_limits_and_the_guardrail(
        self, client: "BedrockRuntimeClient", stub: Stubber
    ) -> None:
        stub.add_response("converse", reply(), expected())
        await chat(client)

    async def test_temperature_is_sent_only_when_set(
        self, client: "BedrockRuntimeClient", stub: Stubber
    ) -> None:
        stub.add_response(
            "converse", reply(), expected(inferenceConfig={"maxTokens": 64, "temperature": 0.0})
        )
        await chat(client, replace(REQUEST, temperature=0.0))

    async def test_cached_system_prompt_ends_with_a_cache_point(
        self, client: "BedrockRuntimeClient", stub: Stubber
    ) -> None:
        system = [{"text": "be brief"}, {"cachePoint": {"type": "default"}}]
        stub.add_response("converse", reply(), expected(system=system))
        await chat(client, replace(REQUEST, cache_system=True))

    async def test_no_cache_point_without_a_system_prompt(
        self, client: "BedrockRuntimeClient", stub: Stubber
    ) -> None:
        stub.add_response("converse", reply(), expected(system=None))
        request = ChatRequest(messages=REQUEST.messages, max_output_tokens=64, cache_system=True)
        await chat(client, request)

    async def test_tools_and_a_forced_tool(
        self, client: "BedrockRuntimeClient", stub: Stubber
    ) -> None:
        schema: JsonObject = {"type": "object", "properties": {"n": {"type": "integer"}}}
        tool = ToolDef(name="submit_result", description="Submit.", parameters=schema)
        config = {
            "tools": [
                {
                    "toolSpec": {
                        "name": "submit_result",
                        "description": "Submit.",
                        "inputSchema": {"json": schema},
                    }
                }
            ],
            "toolChoice": {"tool": {"name": "submit_result"}},
        }
        stub.add_response("converse", reply(), expected(toolConfig=config))
        request = replace(REQUEST, tools=(tool,), force_tool="submit_result")
        await chat(client, request)

    async def test_tool_call_and_reply_round_trip_by_id(
        self, client: "BedrockRuntimeClient", stub: Stubber
    ) -> None:
        messages = (
            Message.user("hi"),
            Message(
                role="assistant",
                blocks=(Text("looking"), ToolCall(name="look", arguments={"a": 1}, id="tu-1")),
            ),
            Message(
                role="user", blocks=(ToolReply(name="look", content={"r": 2}, call_id="tu-1"),)
            ),
        )
        wire = [
            {"role": "user", "content": [{"text": "hi"}]},
            {
                "role": "assistant",
                "content": [
                    {"text": "looking"},
                    {"toolUse": {"toolUseId": "tu-1", "name": "look", "input": {"a": 1}}},
                ],
            },
            {
                "role": "user",
                "content": [{"toolResult": {"toolUseId": "tu-1", "content": [{"json": {"r": 2}}]}}],
            },
        ]
        stub.add_response("converse", reply(), expected(messages=wire))
        await chat(client, replace(REQUEST, messages=messages))

    async def test_empty_text_blocks_are_left_out(
        self, client: "BedrockRuntimeClient", stub: Stubber
    ) -> None:
        messages = (
            Message.user("hi"),
            Message(role="assistant", blocks=(Text(""), ToolCall(name="t", arguments={}, id="1"))),
            Message(role="user", blocks=(ToolReply(name="t", content={}, call_id="1"),)),
        )
        wire = [
            {"role": "user", "content": [{"text": "hi"}]},
            {
                "role": "assistant",
                "content": [{"toolUse": {"toolUseId": "1", "name": "t", "input": {}}}],
            },
            {
                "role": "user",
                "content": [{"toolResult": {"toolUseId": "1", "content": [{"json": {}}]}}],
            },
        ]
        stub.add_response("converse", reply(), expected(messages=wire))
        await chat(client, replace(REQUEST, messages=messages))

    @pytest.mark.parametrize(
        "block",
        [
            ToolCall(name="t", arguments={}),
            ToolReply(name="t", content={}),
        ],
        ids=["call", "reply"],
    )
    async def test_tool_blocks_need_ids(
        self, client: "BedrockRuntimeClient", stub: Stubber, block: ToolCall | ToolReply
    ) -> None:
        role: Literal["user", "assistant"] = "assistant" if isinstance(block, ToolCall) else "user"
        messages = (Message.user("hi"), Message(role=role, blocks=(block,)))
        with pytest.raises(LlmRejectedError, match="id"):
            await chat(client, replace(REQUEST, messages=messages))

    async def test_untrusted_block_must_be_rendered_by_the_gateway(
        self, client: "BedrockRuntimeClient", stub: Stubber
    ) -> None:
        messages = (Message(role="user", blocks=(Untrusted(origin="ado.wiki", text="x"),)),)
        with pytest.raises(LlmRejectedError, match="gateway"):
            await chat(client, replace(REQUEST, messages=messages))

    async def test_model_id_with_spaces_is_a_config_error(
        self, client: "BedrockRuntimeClient", stub: Stubber
    ) -> None:
        with pytest.raises(ConfigError, match="model id"):
            await BedrockChat(client, GUARDRAIL).chat("claude sonnet", REQUEST)


class TestResponse:
    async def test_text_tool_calls_and_usage_with_cache_tokens(
        self, client: "BedrockRuntimeClient", stub: Stubber
    ) -> None:
        usage = {
            "inputTokens": 5,
            "outputTokens": 2,
            "totalTokens": 37,
            "cacheReadInputTokens": 20,
            "cacheWriteInputTokens": 10,
        }
        content: list[dict[str, Any]] = [
            {"text": "calling"},
            {"toolUse": {"toolUseId": "tu-9", "name": "look", "input": {"q": "x"}}},
        ]
        stub.add_response("converse", reply(*content, stop="tool_use", usage=usage), expected())
        response = await chat(client)
        assert response.message.blocks == (
            Text("calling"),
            ToolCall(name="look", arguments={"q": "x"}, id="tu-9"),
        )
        assert (response.stop_reason, response.model, response.guardrail) == (
            "tool_use",
            MODEL,
            "NONE",
        )
        assert response.usage == Usage(
            input_tokens=5, output_tokens=2, cache_read_tokens=20, cache_write_tokens=10
        )

    @pytest.mark.parametrize(
        ("stop", "neutral"),
        [("end_turn", "end"), ("stop_sequence", "end"), ("max_tokens", "max_tokens")],
    )
    async def test_stop_reasons(
        self, client: "BedrockRuntimeClient", stub: Stubber, stop: str, neutral: str
    ) -> None:
        stub.add_response("converse", reply(stop=stop), expected())
        assert (await chat(client)).stop_reason == neutral

    async def test_masked_reply_comes_back_marked_as_intervened(
        self, client: "BedrockRuntimeClient", stub: Stubber
    ) -> None:
        trace = {"guardrail": {"outputAssessments": {"gr1abc": [pii("ANONYMIZED")]}}}
        body = reply({"text": "mail {EMAIL}"}, stop="guardrail_intervened", trace=trace)
        stub.add_response("converse", body, expected())
        response = await chat(client)
        assert (response.text, response.guardrail, response.stop_reason) == (
            "mail {EMAIL}",
            "INTERVENED",
            "end",
        )

    async def test_masked_input_is_marked_as_intervened(
        self, client: "BedrockRuntimeClient", stub: Stubber
    ) -> None:
        trace = {"guardrail": {"inputAssessment": {"gr1abc": pii("ANONYMIZED")}}}
        stub.add_response("converse", reply(stop="guardrail_intervened", trace=trace), expected())
        assert (await chat(client)).guardrail == "INTERVENED"

    @pytest.mark.parametrize(
        "trace",
        [
            {"guardrail": {"inputAssessment": {"gr1abc": pii("BLOCKED")}}},
            {"guardrail": {"outputAssessments": {"gr1abc": [pii("ANONYMIZED"), pii("BLOCKED")]}}},
            None,
        ],
        ids=["input-blocked", "output-blocked", "no-trace"],
    )
    async def test_block_or_unknown_intervention_is_an_error_without_the_match(
        self, client: "BedrockRuntimeClient", stub: Stubber, trace: dict[str, Any] | None
    ) -> None:
        body = reply({"text": "Sorry."}, stop="guardrail_intervened", trace=trace)
        stub.add_response("converse", body, expected())
        with pytest.raises(LlmBlockedError, match="guardrail") as caught:
            await chat(client)
        assert TRACED_EMAIL not in str(caught.value)

    @pytest.mark.parametrize(
        ("stop", "error"),
        [
            ("content_filtered", LlmBlockedError),
            ("malformed_tool_use", LlmOutputInvalidError),
            ("malformed_model_output", LlmOutputInvalidError),
            ("model_context_window_exceeded", LlmRejectedError),
        ],
    )
    async def test_failed_stop_reasons_raise(
        self,
        client: "BedrockRuntimeClient",
        stub: Stubber,
        stop: str,
        error: type[Exception],
    ) -> None:
        stub.add_response("converse", reply(stop=stop), expected())
        with pytest.raises(error, match=stop):
            await chat(client)


class TestErrors:
    @pytest.mark.parametrize(
        ("code", "status", "error"),
        [
            ("ThrottlingException", 429, LlmRateLimitedError),
            ("ServiceUnavailableException", 503, LlmUnavailableError),
            ("InternalServerException", 500, LlmUnavailableError),
            ("ModelNotReadyException", 429, LlmUnavailableError),
            ("ModelTimeoutException", 408, LlmUnavailableError),
            ("ModelErrorException", 424, LlmUnavailableError),
            ("AccessDeniedException", 403, CredentialRejectedError),
            ("ValidationException", 400, LlmRejectedError),
            ("ResourceNotFoundException", 404, LlmRejectedError),
            ("SomethingNew", 500, LlmUnavailableError),
            ("SomethingNew", 400, LlmRejectedError),
        ],
    )
    async def test_service_errors_map_to_the_taxonomy(
        self,
        client: "BedrockRuntimeClient",
        stub: Stubber,
        code: str,
        status: int,
        error: type[Exception],
    ) -> None:
        stub.add_client_error("converse", code, "why", http_status_code=status)
        with pytest.raises(error, match=rf"bedrock {MODEL}: {code}: why"):
            await chat(client)

    async def test_long_service_message_is_cut(
        self, client: "BedrockRuntimeClient", stub: Stubber
    ) -> None:
        stub.add_client_error("converse", "ValidationException", "x" * 1000, http_status_code=400)
        with pytest.raises(LlmRejectedError) as caught:
            await chat(client)
        assert str(caught.value).endswith("x" * 300)
        assert "x" * 301 not in str(caught.value)

    async def test_missing_aws_credentials_is_a_config_error(self) -> None:
        with pytest.raises(ConfigError, match="credentials"):
            await chat(Raising(NoCredentialsError()))  # type: ignore[arg-type]

    async def test_request_the_sdk_refuses_is_rejected_without_its_values(self) -> None:
        failure = ParamValidationError(
            report=f"Invalid type for parameter x, value: {TRACED_EMAIL}"
        )
        with pytest.raises(LlmRejectedError, match="does not match") as caught:
            await chat(Raising(failure))  # type: ignore[arg-type]
        assert TRACED_EMAIL not in str(caught.value)

    async def test_network_failure_is_unavailable(self) -> None:
        failure = EndpointConnectionError(endpoint_url="https://bedrock.invalid")
        with pytest.raises(LlmUnavailableError, match="EndpointConnectionError"):
            await chat(Raising(failure))  # type: ignore[arg-type]


class Raising:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def converse(self, **_: object) -> dict[str, object]:
        raise self.error


class TestClientFactory:
    @pytest.fixture(autouse=True)
    def env_credentials(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
        monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")

    def settings(self, **changes: Any) -> BedrockProviderSettings:
        return BedrockProviderSettings.model_validate(
            {"kind": "bedrock", "region": "ap-south-1", "guardrail": GUARDRAIL, **changes}
        )

    def test_client_uses_the_region_and_leaves_retries_to_the_gateway(self) -> None:
        client = bedrock_client(self.settings(read_timeout_seconds=90))
        assert client.meta.region_name == "ap-south-1"
        assert client.meta.endpoint_url == "https://bedrock-runtime.ap-south-1.amazonaws.com"
        # The Config stub leaves these attributes out.
        config: Any = client.meta.config
        assert config.retries["total_max_attempts"] == 1
        assert config.read_timeout == 90

    def test_client_goes_through_the_vpc_endpoint_when_set(self) -> None:
        endpoint = "https://vpce-0a1b2c.bedrock-runtime.ap-south-1.vpce.amazonaws.com"
        client = bedrock_client(self.settings(endpoint_url=endpoint))
        assert client.meta.endpoint_url.rstrip("/") == endpoint


EMBED_MODEL = "amazon.titan-embed-text-v2:0"


def titan(values: list[float], tokens: int) -> dict[str, Any]:
    data = json.dumps({"embedding": values, "inputTextTokenCount": tokens}).encode()
    return {"body": StreamingBody(io.BytesIO(data), len(data)), "contentType": "application/json"}


def titan_request(text: str, dimensions: int) -> dict[str, Any]:
    body = json.dumps({"inputText": text, "dimensions": dimensions, "normalize": True})
    return {
        "modelId": EMBED_MODEL,
        "body": body,
        "contentType": "application/json",
        "accept": "application/json",
    }


class TestEmbed:
    async def test_embeds_each_text_normalized_and_sums_the_tokens(
        self, client: "BedrockRuntimeClient", stub: Stubber
    ) -> None:
        stub.add_response("invoke_model", titan([0.6, 0.8], 3), titan_request("one", 2))
        stub.add_response("invoke_model", titan([1.0, 0.0], 4), titan_request("two", 2))
        found = await BedrockChat(client, GUARDRAIL).embed(EMBED_MODEL, ["one", "two"], 2)
        assert (found.vectors, found.input_tokens) == (((0.6, 0.8), (1.0, 0.0)), 7)

    async def test_undocumented_body_is_invalid_output(
        self, client: "BedrockRuntimeClient", stub: Stubber
    ) -> None:
        data = b'{"vector": [1]}'
        reply = {"body": StreamingBody(io.BytesIO(data), len(data)), "contentType": "x"}
        stub.add_response("invoke_model", reply, titan_request("one", 1))
        with pytest.raises(LlmOutputInvalidError, match="embedding is not as documented"):
            await BedrockChat(client, GUARDRAIL).embed(EMBED_MODEL, ["one"], 1)

    async def test_throttling_is_rate_limited(
        self, client: "BedrockRuntimeClient", stub: Stubber
    ) -> None:
        stub.add_client_error("invoke_model", "ThrottlingException", "slow", http_status_code=429)
        with pytest.raises(LlmRateLimitedError):
            await BedrockChat(client, GUARDRAIL).embed(EMBED_MODEL, ["one"], 1)
