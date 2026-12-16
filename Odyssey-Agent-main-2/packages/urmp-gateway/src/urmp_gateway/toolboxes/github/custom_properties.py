from urllib.parse import quote

from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role, ToolErrorCode, WouldResult
from urmp_contracts.tools.github import (
    CustomProperties,
    CustomProperty,
    CustomPropertyRef,
    OrgNameArgs,
)

from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.scope import Scope
from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.github.listing import listed, org_path
from urmp_gateway.toolboxes.github.orgs import org_scope
from urmp_gateway.toolboxes.github.writes import plan_write
from urmp_gateway.toolboxes.records import json_object, provider_record

# Org custom property definitions, one property per call (doc 10, 6.3; ADR-043). GitHub's PUT
# replaces the whole definition, and a field left out falls back to its default.
FIELDS = (
    "value_type",
    "required",
    "default_value",
    "description",
    "allowed_values",
    "values_editable_by",
)


def property_scope(args: CustomPropertyRef | CustomProperty) -> Scope:
    return Scope(provider="github", org=args.org)


def _path(org: str, name: str) -> str:
    return f"/orgs/{quote(org, safe='')}/properties/schema/{quote(name, safe='')}"


def _definition(org: str, body: dict[str, JsonValue], path: str) -> CustomProperty:
    fields = {name: body.get(name) for name in ("property_name", *FIELDS)}
    return provider_record(CustomProperty, {"org": org, **fields}, path)


async def get_property_fn(ctx: ToolContext, args: CustomPropertyRef) -> CustomProperty:
    path = _path(args.org, args.property_name)
    return _definition(args.org, json_object((await ctx.github.get(path)).json(), path), path)


get_property = tool(
    name="github.custom_properties.get",
    description="Gets one organization custom property definition: its type, allowed values, "
    "default, description and who may set it.",
    domain=Domain.GOVERNANCE,
    role=Role.READ,
    input_model=CustomPropertyRef,
    output_model=CustomProperty,
    endpoint_class="github.rest.read",
    scope=property_scope,
)(get_property_fn)


# Every definition in one call, for the snapshot (doc 10, 9.1; ADR-055).
async def get_schema_fn(ctx: ToolContext, args: OrgNameArgs) -> CustomProperties:
    path = org_path(args.org, "properties", "schema")
    return CustomProperties(
        items=tuple(_definition(args.org, item, path) for item in await listed(ctx, path))
    )


get_schema = tool(
    name="github.custom_properties.get_schema",
    description="Lists every organization custom property definition: type, allowed values, "
    "default, description and who may set it.",
    domain=Domain.GOVERNANCE,
    role=Role.READ,
    input_model=OrgNameArgs,
    output_model=CustomProperties,
    endpoint_class="github.rest.read",
    scope=org_scope,
)(get_schema_fn)


def property_body(args: CustomProperty) -> dict[str, JsonValue]:
    sent = args.model_dump(mode="json", include=set(FIELDS))
    return {name: sent[name] for name in FIELDS}


async def plan_property(ctx: ToolContext, args: CustomProperty) -> WouldResult:
    ref = CustomPropertyRef(org=args.org, property_name=args.property_name)
    try:
        current: CustomProperty | None = await get_property_fn(ctx, ref)
    except GatewayError as error:
        if error.code is not ToolErrorCode.NOT_FOUND:
            raise
        current = None
    path = _path(args.org, args.property_name)
    return plan_write(
        "github.custom_properties.put", "PUT", path, property_body(args), args, current
    )


async def put_property_fn(ctx: ToolContext, args: CustomProperty) -> CustomProperty:
    path = _path(args.org, args.property_name)
    response = await ctx.github.put(path, json=property_body(args))
    return _definition(args.org, json_object(response.json(), path), path)


def property_key(args: CustomProperty) -> tuple[str, ...]:
    return (args.org, args.property_name)


put_property = tool(
    name="github.custom_properties.put",
    description="Creates or replaces one organization custom property definition; returns "
    "the definition GitHub then holds.",
    domain=Domain.GOVERNANCE,
    role=Role.EXECUTE,
    input_model=CustomProperty,
    output_model=CustomProperty,
    endpoint_class="github.rest.write",
    scope=property_scope,
    natural_key=property_key,
    read_back="github.custom_properties.get",
    dry_run=plan_property,
    request_body=property_body,
)(put_property_fn)
