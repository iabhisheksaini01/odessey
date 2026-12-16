from collections.abc import AsyncIterator

from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role
from urmp_contracts.tools.ado import GraphUser, OrgArgs, SessionToken, SessionTokens

from urmp_gateway.errors import ProviderCallError
from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.ado.base import segment
from urmp_gateway.toolboxes.ado.core import org_scope
from urmp_gateway.toolboxes.ado.graph import VSSPS, list_users_fn
from urmp_gateway.toolboxes.records import json_object, provider_record, unreadable

# The token admin API answers 7.1-preview.1 (observed on the live org). isPublic=false lists
# personal access tokens; true would list SSH keys.
TOKEN_ADMIN_API = {"api-version": "7.1-preview.1", "isPublic": "false"}
# A caller the API refuses (it takes a Project Collection Administrator) cannot see any token.
REFUSED = frozenset({401, 403})


def _scopes(value: JsonValue) -> list[JsonValue]:
    return [*sorted(set(value.split()))] if isinstance(value, str) else []


def _token(raw: dict[str, JsonValue], owner: GraphUser, what: str) -> SessionToken:
    valid_to = raw.get("validTo")
    accounts = raw.get("targetAccounts")
    return provider_record(
        SessionToken,
        {
            "authorization_id": raw.get("authorizationId"),
            "display_name": raw.get("displayName"),
            "scopes": _scopes(raw.get("scope")),
            "target_accounts": accounts if isinstance(accounts, list) else [],
            "valid": raw.get("isValid"),
            # ADO's timestamps carry seven fractional digits; the day is what the record keeps.
            "valid_to": valid_to[:10] if isinstance(valid_to, str) else None,
            "owner_kind": "identity",
            "owner_scope": owner.origin,
            "owner_source_id": owner.origin_id,
        },
        what,
    )


# The page carries its own continuation token, not the x-ms-continuationtoken header.
async def _pages(ctx: ToolContext, path: str) -> AsyncIterator[list[JsonValue]]:
    seen: set[str] = set()
    params = dict(TOKEN_ADMIN_API)
    while True:
        try:
            response = await ctx.ado.get(path, host=VSSPS, params=params)
        except ProviderCallError as error:
            if error.status in REFUSED:
                raise unreadable(
                    path, f"the token admin API refused the caller ({error.status})"
                ) from None
            raise
        page = json_object(response.json(), path)
        value = page.get("value")
        if not isinstance(value, list):
            raise unreadable(path, "expected a value array")
        yield value
        more = page.get("continuationToken")
        if not isinstance(more, str) or not more:
            return
        if more in seen:
            raise unreadable(path, "the continuation token repeats")
        seen.add(more)
        params = {**TOKEN_ADMIN_API, "continuationToken": more}


# Every person's personal access tokens, one person at a time (integrations.pat; ADR-049).
async def list_personal_access_tokens_fn(ctx: ToolContext, args: OrgArgs) -> SessionTokens:
    tokens: list[SessionToken] = []
    for user in (await list_users_fn(ctx, args)).items:
        path = f"/_apis/tokenadmin/personalaccesstokens/{segment(user.descriptor)}"
        async for page in _pages(ctx, path):
            tokens += [_token(json_object(raw, path), user, path) for raw in page]
    return SessionTokens(items=tuple(tokens))


list_personal_access_tokens = tool(
    name="ado.tokens.list_personal_access_tokens",
    description=(
        "Lists every person's personal access tokens: name, scopes, the organizations each"
        " reaches, whether valid, expiry date and owner. Token values are never returned. A"
        " caller the token admin API refuses gets UNREADABLE."
    ),
    domain=Domain.INTEGRATIONS,
    role=Role.READ,
    input_model=OrgArgs,
    output_model=SessionTokens,
    endpoint_class="ado.rest.read",
    scope=org_scope,
)(list_personal_access_tokens_fn)
