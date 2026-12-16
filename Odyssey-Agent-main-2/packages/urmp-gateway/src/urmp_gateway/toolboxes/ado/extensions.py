from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role
from urmp_contracts.tools.ado import InstalledExtension, InstalledExtensions, OrgArgs

from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.ado.base import list_values
from urmp_gateway.toolboxes.ado.core import org_scope
from urmp_gateway.toolboxes.records import json_object, provider_record

# Extension management is on its own host, and answers 400 to api-version 7.1: only the
# preview version is served (observed on the live org).
EXTMGMT = "extmgmt.dev.azure.com"
EXTENSIONS_API = {"api-version": "7.1-preview.1"}


def _flags(value: JsonValue) -> list[JsonValue]:
    if not isinstance(value, str):
        return []
    return [flag.strip() for flag in value.split(",") if flag.strip()]


def _extension(raw: dict[str, JsonValue], what: str) -> InstalledExtension:
    state = json_object(raw.get("installState") or {}, what)
    scopes = raw.get("scopes")
    return provider_record(
        InstalledExtension,
        {
            "publisher_id": raw.get("publisherId"),
            "publisher_name": raw.get("publisherName"),
            "extension_id": raw.get("extensionId"),
            "extension_name": raw.get("extensionName"),
            "version": raw.get("version"),
            "flags": _flags(raw.get("flags")),
            "install_flags": _flags(state.get("flags")),
            "scopes": scopes if isinstance(scopes, list) else [],
        },
        what,
    )


# Every extension installed in the organization, built-in ones included (governance.extension).
async def list_installed_fn(ctx: ToolContext, args: OrgArgs) -> InstalledExtensions:
    path = "/_apis/extensionmanagement/installedextensions"
    raw = await list_values(ctx, path, EXTENSIONS_API, host=EXTMGMT)
    return InstalledExtensions(items=tuple(_extension(item, path) for item in raw))


list_installed = tool(
    name="ado.extensions.list_installed",
    description=(
        "Lists every extension installed in the organization, built-in ones included, with its"
        " publisher, version, flags (builtIn, trusted, disabled) and granted scopes."
    ),
    domain=Domain.GOVERNANCE,
    role=Role.READ,
    input_model=OrgArgs,
    output_model=InstalledExtensions,
    endpoint_class="ado.rest.read",
    scope=org_scope,
)(list_installed_fn)
