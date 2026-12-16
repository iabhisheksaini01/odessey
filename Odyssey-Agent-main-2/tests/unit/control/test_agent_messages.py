import json

import pytest
from urmp_control.agents.messages import decode_message, encode_message
from urmp_control.llm.types import Message, Text, ToolCall, ToolReply, Untrusted

pytestmark = pytest.mark.unit

MESSAGES = [
    Message.user("hi"),
    Message(role="user", blocks=(Text("look"), Untrusted(origin="ado.wiki", text="page"))),
    Message(
        role="assistant",
        blocks=(
            Text("thinking", signature="sig-1"),
            ToolCall(name="ado-git-list_repos", arguments={"project": "p"}, id="c1", signature="s"),
            ToolCall(name="t", arguments={}),
        ),
    ),
    Message(
        role="user",
        blocks=(
            ToolReply(name="ado-git-list_repos", content={"status": "ok"}, call_id="c1"),
            ToolReply(name="t", content={}),
        ),
    ),
]


@pytest.mark.parametrize("message", MESSAGES)
def test_messages_survive_a_json_round_trip(message: Message) -> None:
    encoded = encode_message(message)
    assert decode_message(json.loads(json.dumps(encoded))) == message


def test_encoding_is_plain_json_with_a_type_per_block() -> None:
    encoded = encode_message(MESSAGES[1])
    assert encoded == {
        "role": "user",
        "blocks": [
            {"type": "text", "text": "look", "signature": None},
            {"type": "untrusted", "origin": "ado.wiki", "text": "page"},
        ],
    }


@pytest.mark.parametrize(
    "raw",
    [
        {"role": "user", "blocks": [{"type": "image", "url": "x"}]},
        {"role": "system", "blocks": [{"type": "text", "text": "x", "signature": None}]},
        {"role": "user"},
    ],
    ids=["unknown-block", "unknown-role", "no-blocks"],
)
def test_malformed_stored_message_is_refused(raw: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="stored message"):
        decode_message(raw)  # type: ignore[arg-type]
