import asyncio
import json
import re
from collections.abc import Sequence
from functools import partial
from typing import TYPE_CHECKING, Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError, ParamValidationError
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError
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
from urmp_contracts.settings import BedrockGuardrail, BedrockProviderSettings

from urmp_control.llm.types import (
    Block,
    ChatRequest,
    ChatResponse,
    Embedded,
    GuardrailAction,
    JsonObject,
    Message,
    StopReason,
    Text,
    ToolCall,
    ToolReply,
    Untrusted,
    Usage,
)

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient

# AWS Bedrock Converse API (ADR-003, ADR-029). Field names and stop reasons follow botocore's
# bedrock-runtime service model; the unit tests check requests and responses against it.
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9.:/_-]{0,2047}")
MESSAGE_LIMIT = 300
CONNECT_TIMEOUT_SECONDS = 10
RATE_LIMITED = frozenset({"ThrottlingException", "ServiceQuotaExceededException"})
UNAVAILABLE = frozenset(
    {
        "ServiceUnavailableException",
        "InternalServerException",
        "ModelNotReadyException",
        "ModelTimeoutException",
        "ModelErrorException",
    }
)
CREDENTIALS = frozenset(
    {"AccessDeniedException", "UnrecognizedClientException", "ExpiredTokenException"}
)
STOPS: dict[str, StopReason] = {
    "end_turn": "end",
    "stop_sequence": "end",
    "max_tokens": "max_tokens",
}
BLOCKED_STOPS = frozenset({"content_filtered"})
INVALID_STOPS = frozenset({"malformed_model_output", "malformed_tool_use"})
REJECTED_STOPS = frozenset({"model_context_window_exceeded"})
GUARDRAIL_STOP = "guardrail_intervened"


# The gateway retries (doc 10, 4.1), so the SDK makes one attempt per call. Credentials come
# from the AWS default chain and are read when a call is signed, not here.
def bedrock_client(settings: BedrockProviderSettings) -> "BedrockRuntimeClient":
    config = Config(
        retries={"total_max_attempts": 1, "mode": "standard"},
        connect_timeout=CONNECT_TIMEOUT_SECONDS,
        read_timeout=settings.read_timeout_seconds,
    )
    endpoint = str(settings.endpoint_url) if settings.endpoint_url is not None else None
    return boto3.session.Session().client(
        "bedrock-runtime", region_name=settings.region, endpoint_url=endpoint, config=config
    )


class _Wire(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class _ToolUse(_Wire):
    tool_use_id: str = Field(alias="toolUseId")
    name: str
    input: dict[str, JsonValue] = Field(default_factory=dict)


class _Block(_Wire):
    text: str | None = None
    tool_use: _ToolUse | None = Field(default=None, alias="toolUse")


class _Message(_Wire):
    content: list[_Block] = Field(default_factory=list)


class _Output(_Wire):
    message: _Message = Field(default_factory=_Message)


class _Usage(_Wire):
    input_tokens: int = Field(alias="inputTokens")
    output_tokens: int = Field(alias="outputTokens")
    cache_read: int = Field(default=0, alias="cacheReadInputTokens")
    cache_write: int = Field(default=0, alias="cacheWriteInputTokens")


class _Trace(_Wire):
    guardrail: JsonValue = None


class _Response(_Wire):
    output: _Output
    stop_reason: str = Field(alias="stopReason")
    usage: _Usage
    trace: _Trace = Field(default_factory=_Trace)


def _content(model: str, block: Block) -> JsonObject | None:
    match block:
        case Text(text=text):
            return {"text": text} if text else None
        case ToolCall(name=name, arguments=arguments, id=id_):
            if id_ is None:
                raise LlmRejectedError(f"bedrock {model}: tool call {name} has no id")
            return {"toolUse": {"toolUseId": id_, "name": name, "input": arguments}}
        case ToolReply(content=content, call_id=call_id, name=name):
            if call_id is None:
                raise LlmRejectedError(f"bedrock {model}: tool reply {name} has no call id")
            return {"toolResult": {"toolUseId": call_id, "content": [{"json": content}]}}
        case Untrusted():
            raise LlmRejectedError(
                f"bedrock {model}: untrusted text must be rendered by the gateway"
            )


def _message(model: str, message: Message) -> JsonObject:
    content = [c for c in (_content(model, b) for b in message.blocks) if c is not None]
    return {"role": message.role, "content": list[JsonValue](content)}


def request_body(model: str, request: ChatRequest, guardrail: BedrockGuardrail) -> JsonObject:
    inference: JsonObject = {"maxTokens": request.max_output_tokens}
    if request.temperature is not None:
        inference["temperature"] = request.temperature
    body: JsonObject = {
        "modelId": model,
        "messages": [_message(model, m) for m in request.messages],
        "inferenceConfig": inference,
        # trace "enabled" reports each policy's action, the only way to tell a masked reply
        # from a blocked one; the trace's match values are never read or kept.
        "guardrailConfig": {
            "guardrailIdentifier": guardrail.id,
            "guardrailVersion": guardrail.version,
            "trace": "enabled",
        },
    }
    if request.system:
        system: list[JsonValue] = [{"text": request.system}]
        if request.cache_system:
            system.append({"cachePoint": {"type": "default"}})
        body["system"] = system
    if request.tools:
        tools: list[JsonValue] = [
            {
                "toolSpec": {
                    "name": t.name,
                    "description": t.description,
                    "inputSchema": {"json": t.parameters},
                }
            }
            for t in request.tools
        ]
        config: JsonObject = {"tools": tools}
        if request.force_tool is not None:
            config["toolChoice"] = {"tool": {"name": request.force_tool}}
        body["toolConfig"] = config
    return body


def _actions(value: JsonValue) -> set[str]:
    if isinstance(value, list):
        return {a for item in value for a in _actions(item)}
    if isinstance(value, dict):
        found = {a for item in value.values() for a in _actions(item)}
        action = value.get("action")
        return found | {action} if isinstance(action, str) else found
    return set()


# Masking and blocking both stop with guardrail_intervened; only the trace tells them apart.
# Without a trace, or with any block, the reply is treated as blocked.
def _guardrail(model: str, wire: _Response) -> GuardrailAction:
    if wire.stop_reason != GUARDRAIL_STOP:
        return "NONE"
    actions = _actions(wire.trace.guardrail)
    if "BLOCKED" in actions or "ANONYMIZED" not in actions:
        raise LlmBlockedError(f"bedrock {model}: guardrail blocked the request or reply")
    return "INTERVENED"


def _block(block: _Block) -> Block | None:
    if block.tool_use is not None:
        use = block.tool_use
        return ToolCall(name=use.name, arguments=use.input, id=use.tool_use_id)
    if block.text is not None:
        return Text(block.text)
    return None


def parse_response(model: str, payload: object) -> ChatResponse:
    try:
        wire = _Response.model_validate(payload)
    except ValidationError as error:
        detail = describe_validation_error(error)
        raise LlmOutputInvalidError(f"bedrock {model}: unexpected response: {detail}") from None
    reason = wire.stop_reason
    if reason in BLOCKED_STOPS:
        raise LlmBlockedError(f"bedrock {model}: stop reason {reason}")
    if reason in INVALID_STOPS:
        raise LlmOutputInvalidError(f"bedrock {model}: stop reason {reason}")
    if reason in REJECTED_STOPS:
        raise LlmRejectedError(f"bedrock {model}: stop reason {reason}")
    guardrail = _guardrail(model, wire)
    blocks = tuple(b for b in map(_block, wire.output.message.content) if b is not None)
    stop: StopReason
    if any(isinstance(b, ToolCall) for b in blocks):
        stop = "tool_use"
    elif reason in STOPS or reason == GUARDRAIL_STOP:
        stop = STOPS.get(reason, "end")
    else:
        raise LlmOutputInvalidError(f"bedrock {model}: stop reason {reason}")
    usage = wire.usage
    return ChatResponse(
        message=Message(role="assistant", blocks=blocks or (Text(""),)),
        stop_reason=stop,
        usage=Usage(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_tokens=usage.cache_read,
            cache_write_tokens=usage.cache_write,
        ),
        model=model,
        guardrail=guardrail,
    )


# The service message names the field or limit at fault. It is provider text, so it is cut
# short in case it quotes the request.
class _TitanEmbedding(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)
    embedding: list[float]
    input_text_token_count: int = Field(default=0, alias="inputTextTokenCount")


def _client_error(model: str, error: ClientError) -> UrmpError:
    detail = error.response.get("Error", {})
    code = detail.get("Code", "")
    message = detail.get("Message", "")[:MESSAGE_LIMIT]
    status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
    text = f"bedrock {model}: {code}: {message}"
    if code in RATE_LIMITED:
        return LlmRateLimitedError(text)
    if code in UNAVAILABLE or status >= 500:
        return LlmUnavailableError(text)
    if code in CREDENTIALS:
        return CredentialRejectedError(text)
    return LlmRejectedError(text)


class BedrockChat:
    def __init__(self, client: "BedrockRuntimeClient", guardrail: BedrockGuardrail) -> None:
        self.client = client
        self.guardrail = guardrail

    async def chat(self, model: str, request: ChatRequest) -> ChatResponse:
        if not MODEL_ID.fullmatch(model):
            raise ConfigError(f"bedrock model id {model!r} is not a model or inference profile id")
        # The client's TypedDicts do not take a JSON object; botocore checks the body against the
        # service model before sending.
        body: Any = request_body(model, request, self.guardrail)
        try:
            payload = await asyncio.to_thread(partial(self.client.converse, **body))
        except ClientError as error:
            raise _client_error(model, error) from None
        except NoCredentialsError:
            raise ConfigError(f"bedrock {model}: no AWS credentials found") from None
        except ParamValidationError:
            # Its report quotes request values, so only the fact is kept.
            raise LlmRejectedError(f"bedrock {model}: request does not match the API") from None
        except BotoCoreError as error:
            raise LlmUnavailableError(f"bedrock {model}: {type(error).__name__}") from None
        return parse_response(model, payload)

    # Embeddings for the rule library (ADR-063): Titan text embeddings take one text a call;
    # normalized, so cosine and inner product agree.
    async def embed(self, model: str, texts: Sequence[str], dimensions: int) -> Embedded:
        if not MODEL_ID.fullmatch(model):
            raise ConfigError(f"bedrock model id {model!r} is not a model or inference profile id")
        vectors: list[tuple[float, ...]] = []
        tokens = 0
        for text in texts:
            body = json.dumps({"inputText": text, "dimensions": dimensions, "normalize": True})
            try:
                reply = await asyncio.to_thread(
                    partial(self.client.invoke_model, modelId=model, body=body,
                            contentType="application/json", accept="application/json")
                )  # fmt: skip
            except ClientError as error:
                raise _client_error(model, error) from None
            except NoCredentialsError:
                raise ConfigError(f"bedrock {model}: no AWS credentials found") from None
            except BotoCoreError as error:
                raise LlmUnavailableError(f"bedrock {model}: {type(error).__name__}") from None
            try:
                found = _TitanEmbedding.model_validate_json(reply["body"].read())
            except ValidationError:
                raise LlmOutputInvalidError(
                    f"bedrock {model}: embedding is not as documented"
                ) from None
            vectors.append(tuple(found.embedding))
            tokens += found.input_text_token_count
        return Embedded(vectors=tuple(vectors), input_tokens=tokens)
