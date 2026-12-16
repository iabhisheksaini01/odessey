from typing import cast

from pydantic import JsonValue

from urmp_control.llm.types import Block, JsonObject, Message, Text, ToolCall, ToolReply, Untrusted

# Messages as plain JSON, so agent checkpoints hold no pickled or rebuilt Python objects
# (ADR-030).


def _encode_block(block: Block) -> JsonObject:
    match block:
        case Text(text, signature):
            return {"type": "text", "text": text, "signature": signature}
        case ToolCall(name, arguments, call_id, signature):
            return {
                "type": "tool_call",
                "name": name,
                "arguments": arguments,
                "id": call_id,
                "signature": signature,
            }
        case ToolReply(name, content, call_id):
            return {"type": "tool_reply", "name": name, "content": content, "call_id": call_id}
        case Untrusted(origin, text):
            return {"type": "untrusted", "origin": origin, "text": text}


def encode_message(message: Message) -> JsonObject:
    blocks: list[JsonValue] = [_encode_block(b) for b in message.blocks]
    return {"role": message.role, "blocks": blocks}


def _decode_block(raw: JsonObject) -> Block:
    match raw:
        case {"type": "text", "text": str(text), "signature": str() | None as signature}:
            return Text(text, signature)
        case {
            "type": "tool_call",
            "name": str(name),
            "arguments": dict() as arguments,
            "id": str() | None as call_id,
            "signature": str() | None as signature,
        }:
            return ToolCall(name, cast(JsonObject, arguments), call_id, signature)
        case {
            "type": "tool_reply",
            "name": str(name),
            "content": dict() as content,
            "call_id": str() | None as call_id,
        }:
            return ToolReply(name, cast(JsonObject, content), call_id)
        case {"type": "untrusted", "origin": str(origin), "text": str(text)}:
            return Untrusted(origin, text)
    raise ValueError(f"stored message has an unknown block: {raw.get('type')!r}")


def decode_message(raw: JsonObject) -> Message:
    match raw:
        case {"role": "user" | "assistant" as role, "blocks": list() as blocks} if all(
            isinstance(b, dict) for b in blocks
        ):
            return Message(
                role=role, blocks=tuple(_decode_block(cast(JsonObject, b)) for b in blocks)
            )
    raise ValueError("stored message needs a user or assistant role and a list of blocks")
