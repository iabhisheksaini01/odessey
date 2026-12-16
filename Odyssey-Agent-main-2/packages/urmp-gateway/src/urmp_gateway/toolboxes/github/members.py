from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role
from urmp_contracts.tools.github import (
    OrgMember,
    OrgMembers,
    OrgNameArgs,
    SamlIdentities,
    SamlIdentity,
)

from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.github.orgs import org_scope
from urmp_gateway.toolboxes.records import json_object, provider_record, unreadable

# The target organization's people, for identity resolution (doc 10, 8.3; ADR-053).
PAGE = "100"
ROLES = ("admin", "member")
MAX_PAGES = 100
SAML_QUERY = """
query($org: String!, $after: String) {
  organization(login: $org) {
    samlIdentityProvider {
      externalIdentities(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { samlIdentity { nameId } user { login } }
      }
    }
  }
}
"""


async def list_members_fn(ctx: ToolContext, args: OrgNameArgs) -> OrgMembers:
    path = f"/orgs/{args.org}/members"
    members: list[OrgMember] = []
    for role in ROLES:
        async for page in ctx.github.pages(path, params={"role": role, "per_page": PAGE}):
            body = page.json()
            if not isinstance(body, list):
                raise unreadable(path, "expected a list of members")
            members += [
                provider_record(
                    OrgMember,
                    {"login": item.get("login"), "id": item.get("id"), "role": role},
                    path,
                )
                for item in (json_object(raw, path) for raw in body)
            ]
    return OrgMembers(items=tuple(sorted(members, key=lambda m: m.login.lower())))


def _identities(body: dict[str, JsonValue], what: str) -> dict[str, JsonValue] | None:
    if body.get("errors"):
        raise unreadable(what, "the GraphQL query returned errors")
    data = json_object(body.get("data") or {}, what)
    org = json_object(data.get("organization") or {}, what)
    provider = org.get("samlIdentityProvider")
    if provider is None:
        return None
    return json_object(json_object(provider, what).get("externalIdentities") or {}, what)


def _identity(node: JsonValue, what: str) -> SamlIdentity:
    item = json_object(node, what)
    saml = json_object(item.get("samlIdentity") or {}, what)
    user = item.get("user")
    login = json_object(user, what).get("login") if user is not None else None
    return provider_record(SamlIdentity, {"name_id": saml.get("nameId"), "login": login}, what)


async def list_saml_identities_fn(ctx: ToolContext, args: OrgNameArgs) -> SamlIdentities:
    what = "graphql samlIdentityProvider"
    found: list[SamlIdentity] = []
    after: JsonValue = None
    for _ in range(MAX_PAGES):
        query: JsonValue = {"query": SAML_QUERY, "variables": {"org": args.org, "after": after}}
        body = json_object((await ctx.github.post("/graphql", json=query)).json(), what)
        page = _identities(body, what)
        if page is None:
            return SamlIdentities(available=False)
        nodes = page.get("nodes")
        if not isinstance(nodes, list):
            raise unreadable(what, "externalIdentities has no nodes")
        found += [_identity(node, what) for node in nodes]
        info = json_object(page.get("pageInfo") or {}, what)
        if not info.get("hasNextPage"):
            return SamlIdentities(available=True, items=tuple(found))
        after = info.get("endCursor")
    raise unreadable(what, f"more than {MAX_PAGES} pages")


list_members = tool(
    name="github.orgs.list_members",
    description="Lists an organization's members with login, id and role (admin or member).",
    domain=Domain.IDENTITY,
    role=Role.READ,
    input_model=OrgNameArgs,
    output_model=OrgMembers,
    endpoint_class="github.rest.read",
    scope=org_scope,
)(list_members_fn)

list_saml_identities = tool(
    name="github.orgs.list_saml_identities",
    description=(
        "Lists an organization's SAML identities (name id and linked login). available is false"
        " when the organization has no SAML single sign-on."
    ),
    domain=Domain.IDENTITY,
    role=Role.READ,
    input_model=OrgNameArgs,
    output_model=SamlIdentities,
    endpoint_class="github.graphql",
    scope=org_scope,
)(list_saml_identities_fn)
