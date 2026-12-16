import json
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from urmp_contracts.errors import (
    ConfigError,
    CredentialRejectedError,
    LlmBlockedError,
    LlmOutputInvalidError,
    LlmRateLimitedError,
    LlmRejectedError,
    LlmUnavailableError,
    UrmpError,
)
from urmp_control.llm.gemini import GeminiChat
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

pytestmark = pytest.mark.unit

# Responses are hand-built from the documented generateContent shape, so each edge case can be
# set up. tests/live/test_gemini_live.py runs the same paths against the real API.
KEY = "test-key-value"
MODEL = "gemini-3.8-flash"
EMBED_MODEL = "gemini-embedding-001"
URL = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"


class Api:
    def __init__(self, *responses: httpx.Response | Exception) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.responses.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    @property
    def body(self) -> Any:
        (request,) = self.requests
        return json.loads(request.content)


async def api_key() -> SecretStr:
    return SecretStr(KEY)


def chat(api: Api) -> GeminiChat:
    return GeminiChat(httpx.AsyncClient(transport=httpx.MockTransport(api)), api_key)


def ok(*parts: dict[str, Any], finish: str = "STOP", **extra: Any) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "candidates": [
                {"content": {"role": "model", "parts": list(parts)}, "finishReason": finish}
            ],
            "usageMetadata": {
                "promptTokenCount": 12,
                "candidatesTokenCount": 5,
                "thoughtsTokenCount": 7,
                "totalTokenCount": 24,
            },
            "modelVersion": f"{MODEL}-001",
            **extra,
        },
    )


def failed(status: int, code: str, message: str = "details") -> httpx.Response:
    return httpx.Response(
        status, json={"error": {"code": status, "status": code, "message": message}}
    )


def ask(text: str = "hi", **fields: Any) -> ChatRequest:
    return ChatRequest(messages=(Message.user(text),), max_output_tokens=256, **fields)


SCHEMA: JsonObject = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}


class TestRequest:
    async def test_posts_to_the_model_with_the_key_in_a_header(self) -> None:
        api = Api(ok({"text": "hello"}))
        await chat(api).chat(MODEL, ask())
        (request,) = api.requests
        assert (request.method, str(request.url)) == ("POST", URL)
        assert request.headers["x-goog-api-key"] == KEY
        assert KEY not in str(request.url)

    async def test_plain_prompt_body(self) -> None:
        api = Api(ok({"text": "hello"}))
        await chat(api).chat(MODEL, ask("hi", system="be brief"))
        assert api.body == {
            "systemInstruction": {"parts": [{"text": "be brief"}]},
            "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
            "generationConfig": {"maxOutputTokens": 256},
        }

    async def test_temperature_is_sent_only_when_set(self) -> None:
        api = Api(ok({"text": "hello"}))
        await chat(api).chat(MODEL, ask(temperature=0.2))
        assert api.body["generationConfig"] == {"maxOutputTokens": 256, "temperature": 0.2}

    async def test_tools_and_forced_tool(self) -> None:
        api = Api(ok({"text": "hello"}))
        tool = ToolDef(name="count", description="Count things.", parameters=SCHEMA)
        await chat(api).chat(MODEL, ask(tools=(tool,), force_tool="count"))
        assert api.body["tools"] == [
            {
                "functionDeclarations": [
                    {
                        "name": "count",
                        "description": "Count things.",
                        "parametersJsonSchema": SCHEMA,
                    }
                ]
            }
        ]
        assert api.body["toolConfig"] == {
            "functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["count"]}
        }

    async def test_tools_without_forcing_leave_the_choice_to_the_model(self) -> None:
        api = Api(ok({"text": "hello"}))
        tool = ToolDef(name="count", description="Count things.", parameters=SCHEMA)
        await chat(api).chat(MODEL, ask(tools=(tool,)))
        assert "toolConfig" not in api.body

    async def test_assistant_turn_and_tool_reply_go_back_with_ids_and_signatures(self) -> None:
        api = Api(ok({"text": "done"}))
        history = (
            Message.user("count"),
            Message(
                role="assistant",
                blocks=(
                    Text("checking", signature="sig-a"),
                    ToolCall(name="count", arguments={"n": 1}, id="call-1", signature="sig-b"),
                ),
            ),
            Message(
                role="user", blocks=(ToolReply(name="count", content={"n": 2}, call_id="call-1"),)
            ),
        )
        await chat(api).chat(MODEL, ChatRequest(messages=history, max_output_tokens=64))
        assert api.body["contents"][1:] == [
            {
                "role": "model",
                "parts": [
                    {"text": "checking", "thoughtSignature": "sig-a"},
                    {
                        "functionCall": {"name": "count", "args": {"n": 1}, "id": "call-1"},
                        "thoughtSignature": "sig-b",
                    },
                ],
            },
            {
                "role": "user",
                "parts": [
                    {"functionResponse": {"name": "count", "response": {"n": 2}, "id": "call-1"}}
                ],
            },
        ]

    async def test_call_without_id_or_signature_sends_neither(self) -> None:
        api = Api(ok({"text": "done"}))
        history = (
            Message.user("count"),
            Message(role="assistant", blocks=(ToolCall(name="count", arguments={}),)),
            Message(role="user", blocks=(ToolReply(name="count", content={"n": 2}),)),
        )
        await chat(api).chat(MODEL, ChatRequest(messages=history, max_output_tokens=64))
        assert api.body["contents"][1]["parts"] == [{"functionCall": {"name": "count", "args": {}}}]
        assert api.body["contents"][2]["parts"] == [
            {"functionResponse": {"name": "count", "response": {"n": 2}}}
        ]

    async def test_untrusted_block_must_be_rendered_by_the_gateway(self) -> None:
        api = Api()
        request = ChatRequest(
            messages=(Message(role="user", blocks=(Untrusted(origin="ado.wiki", text="x"),)),),
            max_output_tokens=8,
        )
        with pytest.raises(LlmRejectedError, match="gateway"):
            await chat(api).chat(MODEL, request)
        assert api.requests == []

    @pytest.mark.parametrize("model", ["../files", "gemini flash", "models/x?alt=sse", ""])
    async def test_model_id_must_be_a_plain_name(self, model: str) -> None:
        api = Api()
        with pytest.raises(ConfigError, match="model"):
            await chat(api).chat(model, ask())
        assert api.requests == []


class TestResponse:
    async def test_text_reply(self) -> None:
        response = await chat(Api(ok({"text": "hel"}, {"text": "lo"}))).chat(MODEL, ask())
        assert (response.text, response.stop_reason, response.tool_calls) == ("hello", "end", ())
        assert response.message.role == "assistant"
        assert response.model == f"{MODEL}-001"

    async def test_usage_counts_thinking_as_output(self) -> None:
        response = await chat(Api(ok({"text": "x"}))).chat(MODEL, ask())
        assert (response.usage.input_tokens, response.usage.output_tokens) == (12, 12)

    async def test_implicitly_cached_prompt_tokens_are_counted_apart(self) -> None:
        usage = {
            "promptTokenCount": 5000,
            "cachedContentTokenCount": 4096,
            "candidatesTokenCount": 3,
        }
        response = await chat(Api(ok({"text": "x"}, usageMetadata=usage))).chat(MODEL, ask())
        assert response.usage == Usage(input_tokens=904, output_tokens=3, cache_read_tokens=4096)

    async def test_missing_usage_counts_zero(self) -> None:
        reply = httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "x"}]}, "finishReason": "STOP"}]},
        )
        response = await chat(Api(reply)).chat(MODEL, ask())
        assert (response.usage.input_tokens, response.usage.output_tokens) == (0, 0)
        assert response.model == MODEL

    async def test_function_call_is_a_tool_call_with_its_signature(self) -> None:
        part = {
            "functionCall": {"name": "count", "args": {"n": 3}, "id": "call-9"},
            "thoughtSignature": "sig-1",
        }
        response = await chat(Api(ok(part))).chat(MODEL, ask())
        assert response.stop_reason == "tool_use"
        assert response.tool_calls == (
            ToolCall(name="count", arguments={"n": 3}, id="call-9", signature="sig-1"),
        )

    async def test_function_call_without_args_has_empty_arguments(self) -> None:
        response = await chat(Api(ok({"functionCall": {"name": "count"}}))).chat(MODEL, ask())
        assert response.tool_calls == (ToolCall(name="count", arguments={}),)

    async def test_signature_on_an_empty_part_is_kept_for_the_next_turn(self) -> None:
        response = await chat(Api(ok({"text": "x"}, {"thoughtSignature": "sig-2"}))).chat(
            MODEL, ask()
        )
        assert response.message.blocks == (Text("x"), Text("", signature="sig-2"))

    async def test_thought_parts_are_left_out(self) -> None:
        reply = ok({"text": "thinking...", "thought": True}, {"text": "answer"})
        response = await chat(Api(reply)).chat(MODEL, ask())
        assert response.text == "answer"

    async def test_max_tokens_is_reported(self) -> None:
        response = await chat(Api(ok({"text": "trunc"}, finish="MAX_TOKENS"))).chat(MODEL, ask())
        assert response.stop_reason == "max_tokens"

    # A thinking model can spend the whole budget thinking and return no parts at all.
    async def test_reply_without_parts_is_empty_text(self) -> None:
        response = await chat(Api(ok(finish="MAX_TOKENS"))).chat(MODEL, ask())
        assert (response.text, response.stop_reason) == ("", "max_tokens")

    async def test_unknown_response_fields_are_ignored(self) -> None:
        reply = ok({"text": "x", "newField": 1}, responseId="r-1")
        assert (await chat(Api(reply)).chat(MODEL, ask())).text == "x"

    @pytest.mark.parametrize(
        "reason", ["SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"]
    )
    async def test_blocked_reply_is_a_blocked_error(self, reason: str) -> None:
        with pytest.raises(LlmBlockedError, match=reason):
            await chat(Api(ok(finish=reason))).chat(MODEL, ask())

    async def test_blocked_prompt_is_a_blocked_error(self) -> None:
        reply = httpx.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}})
        with pytest.raises(LlmBlockedError, match="prompt"):
            await chat(Api(reply)).chat(MODEL, ask())

    async def test_no_candidates_without_a_block_reason_is_invalid_output(self) -> None:
        with pytest.raises(LlmOutputInvalidError, match="no candidates"):
            await chat(Api(httpx.Response(200, json={}))).chat(MODEL, ask())

    @pytest.mark.parametrize("reason", ["MALFORMED_FUNCTION_CALL", "OTHER", None])
    async def test_other_finish_reasons_are_invalid_output(self, reason: str | None) -> None:
        reply = httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "x"}]}, "finishReason": reason}]},
        )
        with pytest.raises(LlmOutputInvalidError, match=str(reason)):
            await chat(Api(reply)).chat(MODEL, ask())

    async def test_response_of_the_wrong_shape_is_invalid_output(self) -> None:
        reply = httpx.Response(200, json={"candidates": "nope"})
        with pytest.raises(LlmOutputInvalidError, match="candidates"):
            await chat(Api(reply)).chat(MODEL, ask())

    async def test_body_that_is_not_json_is_unavailable(self) -> None:
        with pytest.raises(LlmUnavailableError):
            await chat(Api(httpx.Response(200, text="<html>"))).chat(MODEL, ask())


def rate_limited(details: list[Any]) -> httpx.Response:
    error = {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "quota", "details": details}
    return httpx.Response(429, json={"error": error})


RETRY_INFO = "type.googleapis.com/google.rpc.RetryInfo"


class TestErrors:
    @pytest.mark.parametrize(("delay", "seconds"), [("37s", 37.0), ("1.5s", 1.5)])
    async def test_a_rate_limit_carries_the_retry_delay_gemini_names(
        self, delay: str, seconds: float
    ) -> None:
        reply = rate_limited([{"@type": RETRY_INFO, "retryDelay": delay}])
        with pytest.raises(LlmRateLimitedError) as caught:
            await chat(Api(reply)).chat(MODEL, ask())
        assert caught.value.retry_after_seconds == seconds

    @pytest.mark.parametrize(
        "details",
        [[], [{"@type": RETRY_INFO, "retryDelay": "soon"}], [{"@type": "other", "x": 1}], ["x"]],
    )
    async def test_a_rate_limit_without_a_readable_delay_names_none(
        self, details: list[Any]
    ) -> None:
        with pytest.raises(LlmRateLimitedError) as caught:
            await chat(Api(rate_limited(details))).chat(MODEL, ask())
        assert caught.value.retry_after_seconds is None

    @pytest.mark.parametrize(
        ("status", "error", "retryable"),
        [
            (429, LlmRateLimitedError, True),
            (500, LlmUnavailableError, True),
            (503, LlmUnavailableError, True),
            (504, LlmUnavailableError, True),
            (400, LlmRejectedError, False),
            (404, LlmRejectedError, False),
            (401, CredentialRejectedError, False),
            (403, CredentialRejectedError, False),
        ],
    )
    async def test_status_maps_to_the_taxonomy(
        self, status: int, error: type[UrmpError], retryable: bool
    ) -> None:
        with pytest.raises(error) as caught:
            await chat(Api(failed(status, "SOME_STATUS"))).chat(MODEL, ask())
        assert type(caught.value) is error
        assert caught.value.retryable is retryable
        assert f"{status} SOME_STATUS" in str(caught.value)

    async def test_error_names_the_provider_message_but_never_the_key(self) -> None:
        reply = failed(400, "INVALID_ARGUMENT", f"bad field contents[0] {KEY}")
        with pytest.raises(LlmRejectedError) as caught:
            await chat(Api(reply)).chat(MODEL, ask())
        assert "bad field contents[0]" in str(caught.value)
        assert KEY not in str(caught.value)

    async def test_long_provider_message_is_cut(self) -> None:
        with pytest.raises(LlmRejectedError) as caught:
            await chat(Api(failed(400, "INVALID_ARGUMENT", "x" * 5000))).chat(MODEL, ask())
        assert len(str(caught.value)) < 400

    async def test_error_body_that_is_not_json_still_maps(self) -> None:
        with pytest.raises(LlmUnavailableError, match="502"):
            await chat(Api(httpx.Response(502, text="bad gateway"))).chat(MODEL, ask())

    @pytest.mark.parametrize(
        "failure",
        [httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("x")],
    )
    async def test_transport_failure_is_unavailable(self, failure: Exception) -> None:
        with pytest.raises(LlmUnavailableError, match=type(failure).__name__) as caught:
            await chat(Api(failure)).chat(MODEL, ask())
        assert caught.value.__cause__ is None


EMBED_URL = (
    f"https://generativelanguage.googleapis.com/v1beta/models/{EMBED_MODEL}:batchEmbedContents"
)


def embedded(*values: list[float]) -> httpx.Response:
    return httpx.Response(200, json={"embeddings": [{"values": v} for v in values]})


class TestEmbed:
    async def test_sends_every_text_with_the_dimension_and_the_key_in_a_header(self) -> None:
        api = Api(embedded([0.1, 0.2], [0.3, 0.4]))
        await chat(api).embed(EMBED_MODEL, ["one", "two"], 2)
        (request,) = api.requests
        assert str(request.url) == EMBED_URL
        assert request.headers["x-goog-api-key"] == KEY
        assert KEY not in str(request.url)
        assert api.body == {
            "requests": [
                {
                    "model": f"models/{EMBED_MODEL}",
                    "content": {"parts": [{"text": text}]},
                    "outputDimensionality": 2,
                }
                for text in ("one", "two")
            ]
        }

    async def test_returns_the_vectors_in_order(self) -> None:
        found = await chat(Api(embedded([0.1, 0.2], [0.3, 0.4]))).embed(EMBED_MODEL, ["a", "b"], 2)
        assert found.vectors == ((0.1, 0.2), (0.3, 0.4))

    async def test_undocumented_body_is_invalid_output(self) -> None:
        api = Api(httpx.Response(200, json={"embeddings": [{"vector": [1]}]}))
        with pytest.raises(LlmOutputInvalidError, match="embeddings are not as documented"):
            await chat(api).embed(EMBED_MODEL, ["a"], 1)

    async def test_server_error_is_retryable(self) -> None:
        api = Api(httpx.Response(503, json={"error": {"code": 503, "status": "UNAVAILABLE"}}))
        with pytest.raises(LlmUnavailableError):
            await chat(api).embed(EMBED_MODEL, ["a"], 1)

    async def test_model_id_that_is_not_a_plain_name_is_refused(self) -> None:
        api = Api()
        with pytest.raises(ConfigError):
            await chat(api).embed("../models/x", ["a"], 1)
        assert api.requests == []
