import re
from collections.abc import Awaitable, Callable, Sequence

import httpx
from pydantic import BaseModel, ConfigDict, Field, JsonValue, SecretStr, ValidationError
from urmp_contracts.errors import (
    ConfigError,
    CredentialRejectedError,
    LlmBlockedError,
    LlmOutputInvalidError,
    LlmRateLimitedError,
    LlmRejectedError,
    LlmUnavailableError,
    UrmpError,
    describe_validation_error,
)

from urmp_control.llm.types import (
    Block,
    ChatRequest,
    ChatResponse,
    Embedded,
    JsonObject,
    Message,
    StopReason,
    Text,
    ToolCall,
    ToolReply,
    Untrusted,
    Usage,
)

# Gemini API (Google AI Studio keys): POST {BASE_URL}/models/{model}:generateContent.
BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
MODEL_ID = re.compile(r"[a-z0-9][a-z0-9.-]*")
BLOCKED = frozenset({"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"})
MESSAGE_LIMIT = 300

ApiKey = Callable[[], Awaitable[SecretStr]]


# Google adds response fields over time; unknown ones are ignored, the ones read are checked.
class _Wire(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class _FunctionCall(_Wire):
    name: str
    args: dict[str, JsonValue] = Field(default_factory=dict)
    id: str | None = None


class _Part(_Wire):
    text: str | None = None
    thought: bool = False
    thought_signature: str | None = Field(default=None, alias="thoughtSignature")
    function_call: _FunctionCall | None = Field(default=None, alias="functionCall")


class _Content(_Wire):
    parts: list[_Part] = Field(default_factory=list)


class _Candidate(_Wire):
    content: _Content = Field(default_factory=_Content)
    finish_reason: str | None = Field(default=None, alias="finishReason")


# cachedContentTokenCount is the part of promptTokenCount read from the implicit cache.
class _Usage(_Wire):
    prompt_token_count: int = Field(default=0, alias="promptTokenCount")
    cached_content_token_count: int = Field(default=0, alias="cachedContentTokenCount")
    candidates_token_count: int = Field(default=0, alias="candidatesTokenCount")
    thoughts_token_count: int = Field(default=0, alias="thoughtsTokenCount")


class _PromptFeedback(_Wire):
    block_reason: str | None = Field(default=None, alias="blockReason")


class _Response(_Wire):
    candidates: list[_Candidate] = Field(default_factory=list)
    prompt_feedback: _PromptFeedback = Field(
        default_factory=_PromptFeedback, alias="promptFeedback"
    )
    usage_metadata: _Usage = Field(default_factory=_Usage, alias="usageMetadata")
    model_version: str | None = Field(default=None, alias="modelVersion")


def _signed(part: JsonObject, signature: str | None) -> JsonObject:
    return part if signature is None else {**part, "thoughtSignature": signature}


def _with_id(fields: JsonObject, id_: str | None) -> JsonObject:
    return fields if id_ is None else {**fields, "id": id_}


def _part(block: Block) -> JsonObject:
    match block:
        case Text(text=text, signature=signature):
            return _signed({"text": text}, signature)
        case ToolCall(name=name, arguments=arguments, id=id_, signature=signature):
            call = _with_id({"name": name, "args": arguments}, id_)
            return _signed({"functionCall": call}, signature)
        case ToolReply(name=name, content=content, call_id=call_id):
            return {"functionResponse": _with_id({"name": name, "response": content}, call_id)}
        case Untrusted():
            raise LlmRejectedError("gemini: untrusted text must be rendered by the gateway")


def _content(message: Message) -> JsonObject:
    role = "model" if message.role == "assistant" else "user"
    return {"role": role, "parts": [_part(block) for block in message.blocks]}


def request_body(request: ChatRequest) -> JsonObject:
    config: JsonObject = {"maxOutputTokens": request.max_output_tokens}
    # Sent only when asked for: newer Gemini models ignore it and later ones refuse it.
    if request.temperature is not None:
        config["temperature"] = request.temperature
    body: JsonObject = {
        "contents": [_content(message) for message in request.messages],
        "generationConfig": config,
    }
    if request.system is not None:
        body["systemInstruction"] = {"parts": [{"text": request.system}]}
    if request.tools:
        declarations: list[JsonValue] = [
            {"name": t.name, "description": t.description, "parametersJsonSchema": t.parameters}
            for t in request.tools
        ]
        body["tools"] = [{"functionDeclarations": declarations}]
    if request.force_tool is not None:
        body["toolConfig"] = {
            "functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": [request.force_tool]}
        }
    return body


def _block(part: _Part) -> Block | None:
    if part.function_call is not None:
        call = part.function_call
        return ToolCall(
            name=call.name, arguments=call.args, id=call.id, signature=part.thought_signature
        )
    if part.thought:
        return None
    if part.text is None and part.thought_signature is None:
        return None
    return Text(part.text or "", signature=part.thought_signature)


def parse_response(model: str, payload: JsonValue) -> ChatResponse:
    try:
        wire = _Response.model_validate(payload)
    except ValidationError as error:
        detail = describe_validation_error(error)
        raise LlmOutputInvalidError(f"gemini {model}: unexpected response: {detail}") from None
    if not wire.candidates:
        blocked = wire.prompt_feedback.block_reason
        if blocked is not None:
            raise LlmBlockedError(f"gemini {model}: prompt blocked ({blocked})")
        raise LlmOutputInvalidError(f"gemini {model}: no candidates")
    candidate = wire.candidates[0]
    reason = candidate.finish_reason
    if reason in BLOCKED:
        raise LlmBlockedError(f"gemini {model}: reply blocked ({reason})")
    if reason not in ("STOP", "MAX_TOKENS"):
        raise LlmOutputInvalidError(f"gemini {model}: finish reason {reason}")
    blocks = tuple(b for b in map(_block, candidate.content.parts) if b is not None)
    stop: StopReason = "end"
    if reason == "MAX_TOKENS":
        stop = "max_tokens"
    elif any(isinstance(b, ToolCall) for b in blocks):
        stop = "tool_use"
    usage = wire.usage_metadata
    return ChatResponse(
        message=Message(role="assistant", blocks=blocks or (Text(""),)),
        stop_reason=stop,
        # Thinking tokens are billed as output.
        usage=Usage(
            input_tokens=usage.prompt_token_count - usage.cached_content_token_count,
            output_tokens=usage.candidates_token_count + usage.thoughts_token_count,
            cache_read_tokens=usage.cached_content_token_count,
        ),
        model=wire.model_version or model,
    )


# Google's error message describes the request (field paths, the key's state), which is what
# a reader needs to fix it. It is provider text, so the key is scrubbed from it and it is cut
# short in case it quotes request text.
def _status_error(model: str, response: httpx.Response, key: SecretStr) -> UrmpError:
    status_name, message = "", ""
    try:
        error = response.json()["error"]
        status_name, message = str(error.get("status", "")), str(error.get("message", ""))
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    detail = f"gemini {model}: {response.status_code} {status_name}".rstrip()
    if message:
        scrubbed = message.replace(key.get_secret_value(), "<redacted>")
        detail = f"{detail}: {scrubbed[:MESSAGE_LIMIT]}"
    status = response.status_code
    if status == 429:
        return LlmRateLimitedError(detail, retry_after_seconds=_retry_delay(response))
    if status >= 500:
        return LlmUnavailableError(detail)
    if status in (401, 403):
        return CredentialRejectedError(detail)
    return LlmRejectedError(detail)


# A 429 may carry google.rpc.RetryInfo with a duration such as "37s" (ADR-042).
RETRY_INFO = "type.googleapis.com/google.rpc.RetryInfo"
DURATION = re.compile(r"(\d+(?:\.\d+)?)s")


def _retry_delay(response: httpx.Response) -> float | None:
    try:
        details = response.json()["error"]["details"]
    except (ValueError, KeyError, TypeError):
        return None
    for detail in details if isinstance(details, list) else ():
        if isinstance(detail, dict) and detail.get("@type") == RETRY_INFO:
            found = DURATION.fullmatch(str(detail.get("retryDelay", "")))
            return float(found[1]) if found else None
    return None


class _Embedding(_Wire):
    values: list[float]


class _Embeddings(_Wire):
    embeddings: list[_Embedding] = Field(default_factory=list)


class GeminiChat:
    def __init__(self, http: httpx.AsyncClient, api_key: ApiKey, *, base_url: str = BASE_URL):
        self.http = http
        self._api_key = api_key
        self._base_url = base_url

    async def chat(self, model: str, request: ChatRequest) -> ChatResponse:
        if not MODEL_ID.fullmatch(model):
            raise ConfigError(f"gemini model id {model!r} is not a plain model name")
        key = await self._api_key()
        url = f"{self._base_url}/models/{model}:generateContent"
        try:
            # The key goes in a header so it never appears in a URL, log line or error.
            response = await self.http.post(
                url,
                json=request_body(request),
                headers={"x-goog-api-key": key.get_secret_value()},
            )
        except httpx.HTTPError as error:
            raise LlmUnavailableError(f"gemini {model}: {type(error).__name__}") from None
        if response.status_code != httpx.codes.OK:
            raise _status_error(model, response, key)
        try:
            payload = response.json()
        except ValueError:
            raise LlmUnavailableError(f"gemini {model}: response is not JSON") from None
        return parse_response(model, payload)

    # Embeddings for the rule library (ADR-063): one batch request, each text asked for the given
    # dimensions. The API reports no token use for embeddings.
    async def embed(self, model: str, texts: Sequence[str], dimensions: int) -> Embedded:
        if not MODEL_ID.fullmatch(model):
            raise ConfigError(f"gemini model id {model!r} is not a plain model name")
        key = await self._api_key()
        url = f"{self._base_url}/models/{model}:batchEmbedContents"
        body = {"requests": [
            {"model": f"models/{model}", "content": {"parts": [{"text": text}]},
             "outputDimensionality": dimensions}
            for text in texts
        ]}  # fmt: skip
        try:
            response = await self.http.post(
                url, json=body, headers={"x-goog-api-key": key.get_secret_value()}
            )
        except httpx.HTTPError as error:
            raise LlmUnavailableError(f"gemini {model}: {type(error).__name__}") from None
        if response.status_code != httpx.codes.OK:
            raise _status_error(model, response, key)
        try:
            found = _Embeddings.model_validate(response.json())
        except (ValueError, ValidationError):
            raise LlmOutputInvalidError(
                f"gemini {model}: embeddings are not as documented"
            ) from None
        return Embedded(vectors=tuple(tuple(e.values) for e in found.embeddings))
