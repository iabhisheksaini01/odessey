import re
from dataclasses import dataclass
from typing import Literal, Self

from pydantic import JsonValue, model_validator
from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import ChatAlias as ChatAlias
from urmp_contracts.ids import AgentName, NonEmpty, PromptVersion, RunId, Slug

# Provider-neutral request and response types. Adapters translate them to one provider's wire
# format; nothing outside an adapter knows that format (ADR-022).

JsonObject = dict[str, JsonValue]
StopReason = Literal["end", "tool_use", "max_tokens"]
GuardrailAction = Literal["NONE", "INTERVENED"]
ORIGIN = re.compile(r"[a-z0-9][a-z0-9._:/-]*")


# signature: an opaque token some providers attach to reasoning output and require back
# unchanged on the next turn (Gemini thought signatures).
@dataclass(frozen=True, slots=True)
class Text:
    text: str
    signature: str | None = None


@dataclass(frozen=True, slots=True)
class ToolCall:
    name: str
    arguments: JsonObject
    id: str | None = None
    signature: str | None = None


@dataclass(frozen=True, slots=True)
class ToolReply:
    name: str
    content: JsonObject
    call_id: str | None = None


# Text copied from a provider (a work item title, a pipeline file). The LLM gateway wraps it as
# data before any adapter sees it (doc 10, 4.1 and 4.5); origin says where it came from.
@dataclass(frozen=True, slots=True)
class Untrusted:
    origin: str
    text: str

    def __post_init__(self) -> None:
        if not ORIGIN.fullmatch(self.origin):
            raise ValueError(f"untrusted origin must match {ORIGIN.pattern}")


Block = Text | ToolCall | ToolReply | Untrusted


@dataclass(frozen=True, slots=True)
class Message:
    role: Literal["user", "assistant"]
    blocks: tuple[Block, ...]

    def __post_init__(self) -> None:
        if not self.blocks:
            raise ValueError("a message needs blocks")
        wrong: tuple[type, ...] = (
            (ToolReply, Untrusted) if self.role == "assistant" else (ToolCall,)
        )
        for block in self.blocks:
            if isinstance(block, wrong):
                raise ValueError(f"a {self.role} message cannot carry a {type(block).__name__}")

    @classmethod
    def user(cls, text: str) -> Self:
        return cls(role="user", blocks=(Text(text),))


@dataclass(frozen=True, slots=True)
class ToolDef:
    name: str
    description: str
    parameters: JsonObject


@dataclass(frozen=True, slots=True)
class ChatRequest:
    messages: tuple[Message, ...]
    max_output_tokens: int
    system: str | None = None
    tools: tuple[ToolDef, ...] = ()
    force_tool: str | None = None
    temperature: float | None = None
    # Set by the gateway from the route: mark the system prompt for the provider's prompt cache.
    cache_system: bool = False

    def __post_init__(self) -> None:
        if not self.messages:
            raise ValueError("a request needs messages")
        if self.max_output_tokens < 1:
            raise ValueError("max_output_tokens must be positive")
        if self.force_tool is not None and self.force_tool not in {t.name for t in self.tools}:
            raise ValueError(f"force_tool {self.force_tool!r} is not one of the tools")


# input_tokens counts only input read neither from nor into the cache; the three input counts
# add up to the whole prompt. Each is billed at its own price.
@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @property
    def total(self) -> int:
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
        )


@dataclass(frozen=True, slots=True)
class ChatResponse:
    message: Message
    stop_reason: StopReason
    usage: Usage
    model: str
    # INTERVENED: a provider guardrail masked part of the reply and let the rest through.
    guardrail: GuardrailAction = "NONE"

    @property
    def text(self) -> str:
        return "".join(b.text for b in self.message.blocks if isinstance(b, Text))

    @property
    def tool_calls(self) -> tuple[ToolCall, ...]:
        return tuple(b for b in self.message.blocks if isinstance(b, ToolCall))


# Who a model call is for: every call is recorded and budgeted against these (doc 10, 4.1).
class CallContext(ContractModel):
    tenant: Slug
    run_id: RunId
    agent: AgentName
    invocation_id: NonEmpty
    prompt_version: PromptVersion

    @model_validator(mode="after")
    def _prompt_belongs_to_agent(self) -> Self:
        if self.prompt_version.partition("@")[0] != self.agent:
            raise ValueError(f"prompt version {self.prompt_version} is not {self.agent}'s")
        return self


# What an embedding provider returns for a batch of texts, in order (ADR-063).
@dataclass(frozen=True, slots=True)
class Embedded:
    vectors: tuple[tuple[float, ...], ...]
    input_tokens: int = 0
