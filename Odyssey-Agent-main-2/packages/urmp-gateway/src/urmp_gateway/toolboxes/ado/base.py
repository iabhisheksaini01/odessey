from urllib.parse import quote

from pydantic import JsonValue
from urmp_contracts.envelopes import UntrustedText

from urmp_gateway.registry import ToolContext
from urmp_gateway.toolboxes.records import json_object, unreadable

# Each tool pins its api-version (doc 10, 2.10). 7.1 is the newest GA version; connectionData
# answers 400 to it and needs 7.1-preview (Appendix B).
API_7_1 = {"api-version": "7.1"}


# Names go into the path percent-encoded, as one segment each.
def segment(name: str) -> str:
    return quote(name, safe="")


# ADO list responses are {"count": n, "value": [...]}, paged by x-ms-continuationtoken.
async def list_values(
    ctx: ToolContext, path: str, params: dict[str, str], *, host: str | None = None
) -> list[dict[str, JsonValue]]:
    items: list[dict[str, JsonValue]] = []
    async for page in ctx.ado.pages(path, host=host, params=params):
        value = json_object(page.json(), path).get("value")
        if not isinstance(value, list):
            raise unreadable(path, "list response has no value array")
        items.extend(json_object(item, path) for item in value)
    return items


async def get_object(ctx: ToolContext, path: str, params: dict[str, str]) -> dict[str, JsonValue]:
    return json_object((await ctx.ado.get(path, params=params)).json(), path)


def untrusted(text: JsonValue, origin: str) -> JsonValue:
    if not isinstance(text, str) or not text:
        return None
    return UntrustedText(untrusted_text=text, origin=origin).model_dump()


def identity_id(identity: JsonValue) -> JsonValue:
    return identity.get("id") if isinstance(identity, dict) else None
